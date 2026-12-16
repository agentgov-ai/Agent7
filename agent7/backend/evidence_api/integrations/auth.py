"""Authentication for management and ingestion.

Two kinds of caller:

* **Operators** use the dashboard and management API. When
  ``AGENT7_AUTH_MODE=on`` they authenticate with HTTP Basic credentials taken
  from ``AGENT7_ADMIN_USER`` / ``AGENT7_ADMIN_PASSWORD``. Browsers resend Basic
  credentials automatically, so the existing dashboard works unchanged and no
  token is ever stored in browser JavaScript.
* **Integrations** (collector, gateway, SDK) present their own scoped token as
  ``Authorization: Bearer a7i_...`` or ``X-Agent7-Token: a7i_...``. A token is
  bound to one organization and one system and can be revoked individually.

With ``AGENT7_AUTH_MODE`` unset or ``off`` (local development, the existing
test-suite) the legacy endpoints stay open exactly as before. The new
integration endpoints always require an integration token, because they need
to know *which* integration is speaking, not just that someone is.
"""
from __future__ import annotations

import base64
import binascii
import os
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any

from .. import db
from . import store

AUTH_ON = "on"
AUTH_OFF = "off"

#: Paths that never require auth: liveness only, no data.
PUBLIC_PATHS = ("/health", "/healthz", "/product")
PUBLIC_PREFIXES = ("/product/",)

#: Proxy paths that check their own credential in the handler (see proxy/router.py).
SELF_AUTHENTICATED_PATHS = ("/v1/auth/token", "/mcp", "/v1/chat/completions")

#: Paths an integration token may call. Anything else is operator-only.
INGEST_PATHS = ("/evidence/events", "/actions/evaluate", "/actions/record", "/v1/traces", "/v1/logs")
INGEST_PREFIXES = ("/authz/", "/integrations/self")

#: What each integration type may call. A credential only reaches the
#: endpoints its type needs: an observe-only collector token cannot write
#: decisions or action records, and a gateway token cannot post SDK events.
TYPE_PATHS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # integration_type: (exact paths, prefixes)
    "otel_collector": (("/v1/traces", "/v1/logs"), ("/integrations/self",)),
    "gateway": ((), ("/authz/", "/integrations/self")),
    "sdk": (("/evidence/events", "/actions/evaluate", "/actions/record"), ("/integrations/self",)),
}

#: Paths that always demand an integration identity, even in auth-off mode.
IDENTITY_REQUIRED_PATHS = ("/v1/traces", "/v1/logs")
IDENTITY_REQUIRED_PREFIXES = ("/authz/", "/integrations/self")


def auth_mode() -> str:
    return AUTH_ON if os.environ.get("AGENT7_AUTH_MODE", AUTH_OFF).strip().lower() == AUTH_ON else AUTH_OFF


def admin_user() -> str:
    return os.environ.get("AGENT7_ADMIN_USER", "admin")


def admin_password() -> str | None:
    value = os.environ.get("AGENT7_ADMIN_PASSWORD")
    return value if value else None


def validate_configuration() -> list[str]:
    """Startup check. Auth-on without a password must refuse to start."""
    problems: list[str] = []
    if auth_mode() == AUTH_ON:
        password = admin_password()
        if not password:
            problems.append("AGENT7_AUTH_MODE=on requires AGENT7_ADMIN_PASSWORD")
        elif len(password) < 12:
            problems.append("AGENT7_ADMIN_PASSWORD must be at least 12 characters")
    return problems


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def is_ingest(path: str) -> bool:
    return path in INGEST_PATHS or path.startswith(INGEST_PREFIXES)


def requires_identity(path: str) -> bool:
    return path in IDENTITY_REQUIRED_PATHS or path.startswith(IDENTITY_REQUIRED_PREFIXES)


def extract_integration_token(headers: Any) -> str | None:
    """Read a token from X-Agent7-Token or a Bearer Authorization header.

    X-Agent7-Token wins: Envoy forwards the *client's* Authorization header to
    the authorization service, so the gateway's own credential travels in a
    header the client cannot set on its behalf.
    """
    explicit = headers.get("x-agent7-token")
    if explicit:
        return explicit.strip()
    authz = headers.get("authorization") or ""
    if authz.lower().startswith("bearer "):
        candidate = authz[7:].strip()
        if candidate.startswith(store.TOKEN_PREFIX):
            return candidate
    return None


def check_admin(headers: Any) -> bool:
    """True when the request carries valid operator credentials."""
    password = admin_password()
    if not password:
        return False
    authz = headers.get("authorization") or ""
    if not authz.lower().startswith("basic "):
        return False
    try:
        decoded = base64.b64decode(authz[6:].strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return False
    user, _, supplied = decoded.partition(":")
    # Compare bytes (str compare_digest raises on non-ASCII) and evaluate both
    # comparisons so timing does not reveal which part was wrong.
    user_ok = secrets.compare_digest(user.encode("utf-8"), admin_user().encode("utf-8"))
    password_ok = secrets.compare_digest(supplied.encode("utf-8"), password.encode("utf-8"))
    return bool(user_ok & password_ok)


@dataclass
class Principal:
    kind: str  # "admin" | "integration" | "anonymous" | "invalid"
    integration: dict[str, Any] | None = None
    reason: str = "ok"

    @property
    def integration_id(self) -> str | None:
        return self.integration["integration_id"] if self.integration else None

    @property
    def actor(self) -> str:
        if self.kind == "integration" and self.integration:
            return f"integration:{self.integration['integration_id']}"
        if self.kind == "admin":
            return f"admin:{admin_user()}"
        return "anonymous"


def resolve_principal(headers: Any) -> Principal:
    token = extract_integration_token(headers)
    if token:
        conn = db.connect()
        try:
            integration, reason = store.resolve_token(conn, token)
        finally:
            conn.close()
        if integration is not None:
            return Principal("integration", integration)
        # A presented-but-invalid token is never downgraded to anonymous:
        # otherwise a revoked connector would keep writing in auth-off mode.
        return Principal("invalid", None, reason)
    if check_admin(headers):
        return Principal("admin")
    return Principal("anonymous", None, "no_credentials")


def authorize_path(path: str, principal: Principal) -> tuple[bool, int]:
    """Decide whether ``principal`` may call ``path``. Returns (ok, status)."""
    if is_public(path):
        return True, 200
    if path in SELF_AUTHENTICATED_PATHS:
        # The proxy handlers verify their own credential (an a7i_ token for the
        # exchange, a short-lived access token for the proxies). The middleware
        # must not apply the operator or integration-type rules here.
        return True, 200
    if principal.kind == "invalid":
        return False, 401
    if principal.kind == "integration" and principal.integration is not None:
        # Type allow-list applies in every auth mode.
        exact, prefixes = TYPE_PATHS.get(principal.integration["integration_type"], ((), ()))
        return (path in exact or path.startswith(prefixes), 403)
    mode = auth_mode()
    if requires_identity(path):
        # Identity endpoints accept only integrations. An operator testing a
        # gateway decision uses the dedicated simulate endpoint instead.
        return (principal.kind == "integration", 401)
    if mode == AUTH_OFF:
        return True, 200
    if principal.kind == "admin":
        return True, 200
    if principal.kind == "integration" and is_ingest(path):
        return True, 200
    if principal.kind == "integration":
        return False, 403
    return False, 401


# ---------------------------------------------------------------------------
# Backpressure: a per-integration token bucket
# ---------------------------------------------------------------------------

class RateLimiter:
    """Small in-process token bucket keyed by integration id.

    The OTLP exporter retries on HTTP 429 and honours Retry-After, so refusing
    excess load here pushes back on the collector instead of dropping data.
    In-process state is enough for a single API instance; a multi-instance
    deployment needs a shared limiter (documented limitation).
    """

    def __init__(self, rate_per_second: float, burst: int) -> None:
        self.rate = rate_per_second
        self.burst = burst
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def peek(self, key: str) -> float:
        """Tokens currently available for ``key`` (refilled), without consuming."""
        now = time.monotonic()
        with self._lock:
            tokens, last = self._buckets.get(key, (float(self.burst), now))
            return min(float(self.burst), tokens + (now - last) * self.rate)

    def allow(self, key: str) -> tuple[bool, float]:
        now = time.monotonic()
        with self._lock:
            tokens, last = self._buckets.get(key, (float(self.burst), now))
            tokens = min(float(self.burst), tokens + (now - last) * self.rate)
            if tokens >= 1.0:
                self._buckets[key] = (tokens - 1.0, now)
                return True, 0.0
            self._buckets[key] = (tokens, now)
            return False, (1.0 - tokens) / self.rate if self.rate > 0 else 1.0


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


RATE_LIMITER = RateLimiter(
    rate_per_second=_float_env("AGENT7_INGEST_RATE_PER_SECOND", 50.0),
    burst=int(_float_env("AGENT7_INGEST_BURST", 200)),
)
#: The gateway sits on the request path: a 429 there is a fail-closed denial
#: of legitimate traffic, so it gets its own, larger budget.
GATEWAY_RATE_LIMITER = RateLimiter(
    rate_per_second=_float_env("AGENT7_GATEWAY_RATE_PER_SECOND", 500.0),
    burst=int(_float_env("AGENT7_GATEWAY_BURST", 1000)),
)
#: Failed operator logins per client address: 10 per 5 minutes.
LOGIN_FAILURES = RateLimiter(rate_per_second=10 / 300, burst=10)
#: Failed logins for the (single) operator account from anywhere: 50 per 15
#: minutes. Address-independent, so rotating source addresses does not help
#: an attacker; high enough that a lockout needs a sustained attack.
LOGIN_FAILURES_ACCOUNT = RateLimiter(rate_per_second=50 / 900, burst=50)


def client_address(headers: Any, peer: str | None) -> str:
    """Address for throttling: the right-most X-Forwarded-For hop.

    The left-most entries are whatever the client sent; the right-most is the
    one appended by the platform's front end (Cloud Run), which a client
    cannot choose. Without the header, the TCP peer is used.
    """
    forwarded = headers.get("x-forwarded-for") or ""
    hops = [h.strip() for h in forwarded.split(",") if h.strip()]
    return hops[-1][:64] if hops else (peer or "unknown")

MAX_BODY_BYTES = int(_float_env("AGENT7_MAX_BODY_BYTES", 1_048_576))
