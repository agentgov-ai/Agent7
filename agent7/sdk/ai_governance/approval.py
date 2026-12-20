"""Short-lived, request-bound approval tokens.

The signer uses only Python's standard library so the base SDK remains
dependency-free. The secret must stay on the server; browser code must never
receive it. Tokens bind an approval to the Agent7 system, capability, action
type, and sanitized argument fingerprint.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import time
from typing import Any


class ApprovalSigner:
    """Issue and verify opaque HMAC-signed approval tokens."""

    VERSION = 1

    def __init__(self, secret: str | bytes) -> None:
        if isinstance(secret, str):
            secret = secret.encode("utf-8")
        if not secret:
            raise ValueError("approval secret must not be empty")
        self._secret = bytes(secret)

    @staticmethod
    def _encode(payload: dict[str, Any]) -> str:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    @staticmethod
    def _decode(value: str) -> dict[str, Any] | None:
        try:
            padded = value + "=" * (-len(value) % 4)
            decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
            payload = json.loads(decoded.decode("utf-8"))
        except (ValueError, TypeError, UnicodeError, binascii.Error, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    def _sign(self, encoded_payload: str) -> str:
        return hmac.new(
            self._secret,
            encoded_payload.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()

    def argument_hash(self, arguments: dict[str, Any]) -> str:
        """Hash exact call arguments without exposing them to the token."""
        encoded = json.dumps(
            arguments, sort_keys=True, ensure_ascii=False, default=str
        ).encode("utf-8")
        digest = hmac.new(self._secret, encoded, hashlib.sha256).hexdigest()
        return "hmac-sha256:" + digest

    def issue(
        self,
        *,
        system_id: str,
        capability_name: str,
        arguments_hash: str,
        action_type: str | None = None,
        expires_in: int = 300,
        approver_id: str | None = None,
    ) -> str:
        now = int(time.time())
        payload: dict[str, Any] = {
            "v": self.VERSION,
            "system_id": system_id,
            "capability_name": capability_name,
            "arguments_hash": arguments_hash,
            "action_type": action_type,
            "issued_at": now,
            "expires_at": now + int(expires_in),
        }
        if approver_id is not None:
            payload["approver_id_hash"] = hashlib.sha256(
                str(approver_id).encode("utf-8")
            ).hexdigest()
        encoded = self._encode(payload)
        return f"agt1.{encoded}.{self._sign(encoded)}"

    def verify(
        self,
        token: str,
        *,
        system_id: str,
        capability_name: str,
        arguments_hash: str | None,
        action_type: str | None = None,
        now: int | None = None,
    ) -> bool:
        if not isinstance(token, str):
            return False
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != "agt1":
            return False
        encoded, signature = parts[1], parts[2]
        expected = self._sign(encoded)
        if not hmac.compare_digest(signature, expected):
            return False
        payload = self._decode(encoded)
        if payload is None or payload.get("v") != self.VERSION:
            return False
        current = int(time.time()) if now is None else int(now)
        try:
            issued_at = int(payload["issued_at"])
            expires_at = int(payload["expires_at"])
        except (KeyError, TypeError, ValueError):
            return False
        if issued_at > current + 60 or expires_at < current:
            return False
        return (
            payload.get("system_id") == system_id
            and payload.get("capability_name") == capability_name
            and payload.get("arguments_hash") == arguments_hash
            and payload.get("action_type") == action_type
        )


__all__ = ["ApprovalSigner"]
