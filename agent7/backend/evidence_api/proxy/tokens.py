"""Short-lived, audience-bound access tokens for the MCP and LLM proxies.

An integration swaps its long-lived ``a7i_`` credential once at
``POST /v1/auth/token`` and then calls the proxies with a token that expires
in minutes. Every proxy call re-checks the credential and integration in the
database, so revoking a credential takes effect on the next call, not when the
token expires.

Format: compact HS256 JWT built with the standard library (no new dependency).
The signing key comes from ``AGENT7_PROXY_SIGNING_KEY`` (32+ characters). When
it is missing the exchange refuses to issue tokens: fail closed, never a
default key.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sqlite3
import time
import uuid
from typing import Any

from ..integrations import store as integration_store

ISSUER = "agent7"
AUDIENCE = "agent7-gateway"
ALGORITHM = "HS256"
DEFAULT_TTL_SECONDS = 300
MAX_TTL_SECONDS = 900
SCOPES = ["mcp.call", "llm.chat"]


class TokenError(Exception):
    """A token was rejected. ``reason`` is a short code, never a secret."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _signing_key() -> bytes:
    raw = os.environ.get("AGENT7_PROXY_SIGNING_KEY", "")
    if len(raw) < 32:
        raise TokenError("signing_key_unconfigured")
    return raw.encode("utf-8")


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(signing_input: bytes) -> bytes:
    return hmac.new(_signing_key(), signing_input, hashlib.sha256).digest()


def issue(integration: dict[str, Any], credential_id: str, *, ttl: int = DEFAULT_TTL_SECONDS,
          now: int | None = None) -> dict[str, Any]:
    """Mint a token for one integration. Raises TokenError if signing is unconfigured."""
    _signing_key()  # refuse before building anything
    issued_at = int(time.time()) if now is None else now
    lifetime = min(max(int(ttl), 1), MAX_TTL_SECONDS)
    claims = {
        "iss": ISSUER,
        "sub": f"integration:{integration['integration_id']}",
        "aud": AUDIENCE,
        "iat": issued_at,
        "exp": issued_at + lifetime,
        "jti": f"JTI-{uuid.uuid4().hex}",
        # Tenant and system come from the integration row, never from the caller.
        "tenant_id": integration["organization_id"],
        "system_id": integration["system_id"],
        "cred": credential_id,
        "scopes": SCOPES,
    }
    header = {"alg": ALGORITHM, "typ": "JWT"}
    signing_input = (
        _b64encode(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + _b64encode(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode())
    )
    token = signing_input + "." + _b64encode(_sign(signing_input.encode("ascii")))
    return {"access_token": token, "token_type": "Bearer", "expires_in": lifetime}


def verify(token: str, conn: sqlite3.Connection, *, now: int | None = None) -> dict[str, Any]:
    """Return the claims of a live token, or raise TokenError with the reason."""
    parts = token.split(".")
    if len(parts) != 3:
        raise TokenError("malformed")
    try:
        header = json.loads(_b64decode(parts[0]))
        claims = json.loads(_b64decode(parts[1]))
        supplied = _b64decode(parts[2])
    except (ValueError, json.JSONDecodeError):
        raise TokenError("malformed") from None
    # Pin the algorithm: "none" and anything else is refused before the key is used.
    if not isinstance(header, dict) or header.get("alg") != ALGORITHM:
        raise TokenError("unsupported_algorithm")
    expected = _sign(f"{parts[0]}.{parts[1]}".encode("ascii"))
    if not hmac.compare_digest(expected, supplied):
        raise TokenError("bad_signature")
    if claims.get("iss") != ISSUER:
        raise TokenError("wrong_issuer")
    if claims.get("aud") != AUDIENCE:
        raise TokenError("wrong_audience")
    current = int(time.time()) if now is None else now
    if int(claims.get("exp", 0)) <= current:
        raise TokenError("expired")
    _check_live(conn, claims)
    return claims


def _check_live(conn: sqlite3.Connection, claims: dict[str, Any]) -> None:
    """Revocation is terminal: a revoked credential or disabled integration stops at once."""
    row = conn.execute(
        """
        SELECT c.revoked_at, i.status, i.system_id
        FROM integration_credentials c
        JOIN integrations i ON i.integration_id = c.integration_id
        WHERE c.credential_id = ?
        """,
        (claims.get("cred"),),
    ).fetchone()
    if row is None:
        raise TokenError("unknown_credential")
    if row["revoked_at"]:
        raise TokenError("credential_revoked")
    if row["status"] != integration_store.STATUS_ACTIVE:
        raise TokenError(f"integration_{row['status']}")
    if row["system_id"] != claims.get("system_id"):
        raise TokenError("system_mismatch")
