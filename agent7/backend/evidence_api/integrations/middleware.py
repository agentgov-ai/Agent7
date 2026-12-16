"""Request guards: body size, authentication, CSRF and rate limiting.

Installed as the outermost layers so nothing else runs for a request that is
too large, unauthenticated or over its rate budget.
"""
from __future__ import annotations

import json
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import auth

ASGIApp = Callable[[dict[str, Any], Callable[[], Awaitable[dict[str, Any]]], Callable[[dict[str, Any]], Awaitable[None]]], Awaitable[None]]

#: Larger cap for operator uploads such as discovery scans.
MANAGEMENT_MAX_BODY_BYTES = 5 * 1_048_576
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}




class BodyLimitMiddleware:
    """Reject bodies over the limit, including chunked bodies with no length.

    A Content-Length check alone is not enough: a chunked request carries no
    length header, so the stream itself is counted and cut off.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    @staticmethod
    def _limit_for(path: str) -> int:
        return auth.MAX_BODY_BYTES if auth.is_ingest(path) else MANAGEMENT_MAX_BODY_BYTES

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        limit = self._limit_for(scope.get("path", ""))
        headers = {k.lower(): v for k, v in scope.get("headers") or []}
        declared = headers.get(b"content-length")
        if declared is not None:
            try:
                if int(declared) > limit:
                    await _send_json(send, 413, {"detail": f"request body exceeds {limit} bytes"})
                    return
            except ValueError:
                await _send_json(send, 400, {"detail": "invalid Content-Length"})
                return

        received = 0
        started = False
        rejected = False

        async def limited_receive() -> dict[str, Any]:
            nonlocal received, rejected
            if rejected:
                return {"type": "http.disconnect"}
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body") or b"")
                if received > limit:
                    # Answer 413 ourselves and present a disconnect to the app:
                    # frameworks turn exceptions raised while reading the body
                    # into a generic 400, which would hide the real reason.
                    rejected = True
                    if not started:
                        await _send_json(send, 413, {"detail": f"request body exceeds {limit} bytes"})
                    return {"type": "http.disconnect"}
            return message

        async def tracking_send(message: dict[str, Any]) -> None:
            nonlocal started
            if rejected:
                return  # the 413 has been sent; drop whatever the app produces
            if message.get("type") == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except Exception:
            if not rejected:
                raise


async def _send_json(send: Any, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
    })
    await send({"type": "http.response.body", "body": body})


def _origin_allowed(request: Request) -> bool:
    """CSRF guard for cookie-less Basic auth.

    Browsers resend Basic credentials automatically, so a hostile page could
    submit a state-changing request. Browsers always attach Origin to
    cross-origin POST/PATCH/DELETE; requiring it to match our own host blocks
    that, while CLI callers (no Origin header) are unaffected.
    """
    origin = request.headers.get("origin")
    if not origin:
        return True
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    return urlsplit(origin).netloc == host


async def auth_middleware(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    path = request.url.path
    client = auth.client_address(request.headers, request.client.host if request.client else None)
    presented_basic = (request.headers.get("authorization") or "").lower().startswith("basic ")
    if presented_basic and auth.auth_mode() == auth.AUTH_ON:
        # Refuse further attempts from an address, or for the account, with too many failures.
        if auth.LOGIN_FAILURES.peek(client) < 1.0 or auth.LOGIN_FAILURES_ACCOUNT.peek("admin") < 1.0:
            return JSONResponse({"detail": "too many failed logins; try again later"}, status_code=429,
                                headers={"Retry-After": "300"})
    principal = auth.resolve_principal(request.headers)
    if presented_basic and principal.kind != "admin" and auth.auth_mode() == auth.AUTH_ON:
        auth.LOGIN_FAILURES.allow(client)  # consume one failure token
        auth.LOGIN_FAILURES_ACCOUNT.allow("admin")
    allowed, status = auth.authorize_path(path, principal)
    if not allowed:
        headers: dict[str, str] = {}
        if status == 401 and auth.requires_identity(path):
            headers["WWW-Authenticate"] = 'Bearer realm="Agent7 integrations"'
        elif status == 401 and auth.auth_mode() == auth.AUTH_ON:
            headers["WWW-Authenticate"] = 'Basic realm="Agent7", charset="UTF-8"'
        detail = "integration token required" if auth.requires_identity(path) else (
            "authentication required" if status == 401 else "this credential may not call this endpoint")
        return JSONResponse({"detail": detail}, status_code=status, headers=headers)

    if (
        auth.auth_mode() == auth.AUTH_ON
        and principal.kind == "admin"
        and request.method.upper() not in SAFE_METHODS
        and not _origin_allowed(request)
    ):
        return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)

    if principal.kind == "integration" and principal.integration_id:
        limiter = (auth.GATEWAY_RATE_LIMITER if (principal.integration or {}).get("integration_type") == "gateway"
                   else auth.RATE_LIMITER)
        ok, retry_after = limiter.allow(principal.integration_id)
        if not ok:
            return JSONResponse(
                {"detail": "rate limit exceeded"},
                status_code=429,
                headers={"Retry-After": str(max(1, int(retry_after + 0.999)))},
            )

    request.state.principal = principal
    response = await call_next(request)
    if request.method.upper() == "POST" and (path == "/integrations" or path.endswith("/credentials")):
        # These responses carry a one-time token.
        response.headers["Cache-Control"] = "no-store"
    return response
