"""Provider-neutral connector interface."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

PERMISSION_OK = "granted"
PERMISSION_DENIED = "denied"
PERMISSION_ERROR = "error"
PERMISSION_UNTESTED = "untested"

RUN_OK = "ok"
RUN_PARTIAL = "partial"
RUN_ERROR = "error"

#: (method, url, headers, json_body) -> (status, parsed_json_or_None)
HttpFn = Callable[[str, str, dict[str, str], dict[str, Any] | None], tuple[int, Any]]


@dataclass
class ConnectorResult:
    observations: list[dict[str, Any]] = field(default_factory=list)
    permissions: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)

    @property
    def status(self) -> str:
        states = set(self.permissions.values())
        if not self.permissions or states <= {PERMISSION_DENIED, PERMISSION_ERROR, PERMISSION_UNTESTED}:
            return RUN_ERROR
        if states & {PERMISSION_DENIED, PERMISSION_ERROR} or self.errors:
            return RUN_PARTIAL
        return RUN_OK

    def mark(self, permission: str, state: str) -> None:
        # A permission is only "granted" if every call needing it succeeded.
        current = self.permissions.get(permission)
        if current in (PERMISSION_DENIED, PERMISSION_ERROR):
            return
        self.permissions[permission] = state


class CloudConnector(Protocol):
    provider: str

    def collect(self, integration: dict[str, Any]) -> ConnectorResult: ...


def default_http(method: str, url: str, headers: dict[str, str], body: dict[str, Any] | None) -> tuple[int, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = Request(url, data=data, method=method, headers={
        **headers, **({"Content-Type": "application/json"} if data else {})})
    try:
        with urlopen(req, timeout=10) as response:  # noqa: S310 - fixed https/metadata URLs only
            raw = response.read(5_000_000)
            return response.status, json.loads(raw) if raw else None
    except HTTPError as exc:
        try:
            payload = json.loads(exc.read(100_000) or b"null")
        except (ValueError, OSError):
            payload = None
        return exc.code, payload
    except (URLError, TimeoutError, OSError) as exc:
        return 0, {"error": {"message": str(exc)[:300]}}
