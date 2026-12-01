"""HS256 JWTs for the demo and admin-token checks. No external dependency."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time

from fastapi import Header

from .errors import ApiError
from .settings import Settings


def resolve_signing_key(settings: Settings) -> str:
    """The demo JWT key. When unset it is generated once per process, so only a single process can verify it."""
    if not settings.jwt_signing_key:
        settings.jwt_signing_key = secrets.token_hex(32)
    return settings.jwt_signing_key


class InvalidToken(Exception):
    pass


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def jwt_encode(claims: dict, key: str) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64(json.dumps(claims, separators=(",", ":")).encode())
    sig = hmac.new(key.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64(sig)}"


def jwt_decode(token: str, key: str) -> dict:
    try:
        header, payload, sig = token.split(".")
        expected = hmac.new(key.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _unb64(sig)):
            raise InvalidToken("bad signature")
        claims = json.loads(_unb64(payload))
    except InvalidToken:
        raise
    except Exception as exc:
        raise InvalidToken("malformed token") from exc
    if claims.get("exp", 0) < time.time():
        raise InvalidToken("token expired")
    return claims


def admin_guard(expected: str | None):
    """FastAPI dependency factory for `X-Admin-Token` or `Authorization: Bearer` checks."""

    async def check(
        x_admin_token: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> None:
        if not expected:
            raise ApiError(503, "admin_disabled", "SHOPSPHERE_ADMIN_TOKEN is not configured")
        supplied = x_admin_token
        if not supplied and authorization and authorization.lower().startswith("bearer "):
            supplied = authorization[7:]
        if not supplied or not hmac.compare_digest(supplied, expected):
            raise ApiError(401, "unauthorized", "admin token required")

    return check
