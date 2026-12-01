from __future__ import annotations

import time

from fastapi import Header, Request

from shopsphere_common import seed, tracing
from shopsphere_common.app import create_service_app
from shopsphere_common.auth import jwt_encode, resolve_signing_key
from shopsphere_common.errors import ApiError
from shopsphere_common.ids import new_id, user_ref
from shopsphere_common.settings import Settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, display_name TEXT NOT NULL,
  email TEXT NOT NULL, tier TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS sessions (
  token_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, issued_at INTEGER NOT NULL, expires_at INTEGER NOT NULL
);
"""


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env("users-service")
    app = create_service_app(settings, config_defaults={"token_ttl_s": 3600})
    ctx = app.state.ctx
    db = ctx.add_db("users", pool_size=10)
    key = resolve_signing_key(settings)

    @ctx.on_startup
    async def init() -> None:
        await db.init_schema(SCHEMA)
        async with db.connection(timeout_s=5) as conn:
            if (await conn.fetchone("SELECT COUNT(*) AS n FROM users"))["n"] == 0:
                rows = [(u["id"], u["username"], u["display_name"], u["email"], u["tier"]) for u in seed.users(settings.sim_seed)]
                await conn.run_tx(
                    lambda c: c.executemany(
                        "INSERT OR IGNORE INTO users (id, username, display_name, email, tier) VALUES (?,?,?,?,?)", rows
                    )
                )

    @app.post("/internal/login")
    async def login(body: dict):
        username = str(body.get("username", ""))
        async with db.connection() as conn:
            user = await conn.fetchone("SELECT id, display_name, tier FROM users WHERE username = ?", (username,))
            if user is None:
                ctx.log.warn("Sign-in rejected for unknown user")
                raise ApiError(401, "invalid_credentials", "unknown user")
            now = int(time.time())
            ttl = int(ctx.cfg("token_ttl_s"))
            token_id = new_id("sess", 12)
            await conn.execute(
                "INSERT INTO sessions (token_id, user_id, issued_at, expires_at) VALUES (?,?,?,?)",
                (token_id, user["id"], now, now + ttl),
            )
        token = jwt_encode({"sub": user["id"], "jti": token_id, "iat": now, "exp": now + ttl}, key)
        req = tracing.current()
        if req:
            req.user_ref = user_ref(user["id"])
        ctx.log.info("User signed in", user_ref=user_ref(user["id"]))
        return {"token": token, "token_type": "Bearer", "expires_in": ttl, "user": user}

    @app.get("/internal/me")
    async def me(x_user_id: str | None = Header(default=None)):
        if not x_user_id:
            raise ApiError(401, "unauthenticated", "missing user")
        return await _get_user(x_user_id)

    @app.get("/internal/users/{user_id}")
    async def get_user(user_id: str):
        return await _get_user(user_id)

    async def _get_user(user_id: str) -> dict:
        async with db.connection() as conn:
            user = await conn.fetchone("SELECT id, username, display_name, email, tier, created_at FROM users WHERE id = ?", (user_id,))
        if user is None:
            raise ApiError(404, "user_not_found", "user not found")
        return user

    return app
