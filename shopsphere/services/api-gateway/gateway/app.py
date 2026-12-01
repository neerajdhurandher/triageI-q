from __future__ import annotations

import time
from pathlib import Path

from fastapi import Request, Response
from fastapi.responses import HTMLResponse

from shopsphere_common import tracing
from shopsphere_common.app import create_service_app
from shopsphere_common.auth import InvalidToken, jwt_decode, resolve_signing_key
from shopsphere_common.clients import DependencyError
from shopsphere_common.errors import ApiError
from shopsphere_common.ids import user_ref
from shopsphere_common.settings import Settings

STATIC = Path(__file__).parent / "static"
PRODUCT_PARAMS = ("q", "category", "page", "page_size", "with_stock")


class TokenBuckets:
    """Per-key token buckets. Idle keys are dropped so the table stays bounded."""

    def __init__(self) -> None:
        self._buckets: dict[str, tuple[float, float]] = {}

    def take(self, key: str, rate: float, burst: float) -> float:
        """Returns 0 when allowed, otherwise the seconds until a token is available."""
        now = time.monotonic()
        tokens, stamp = self._buckets.get(key, (burst, now))
        tokens = min(burst, tokens + (now - stamp) * rate)
        if tokens < 1:
            self._buckets[key] = (tokens, now)
            return (1 - tokens) / max(rate, 0.001)
        self._buckets[key] = (tokens - 1, now)
        if len(self._buckets) > 5000:
            horizon = now - 60
            self._buckets = {k: v for k, v in self._buckets.items() if v[1] > horizon}
        return 0.0


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env("api-gateway")
    app = create_service_app(
        settings,
        config_defaults={
            "rate_limit_rps": 10,
            "rate_limit_burst": 30,
            "anon_rate_limit_rps": 200,
            "anon_rate_limit_burst": 400,
            "users_timeout_ms": 1500,
            "catalog_timeout_ms": 2000,
            "cart_timeout_ms": 3000,
            "orders_timeout_ms": 12000,
        },
    )
    ctx = app.state.ctx
    key = resolve_signing_key(settings)
    buckets = TokenBuckets()
    limited_total = ctx.metrics.counter("gateway_rate_limited_total", "Requests rejected by the rate limiter", ["scope"])

    users = ctx.client("users-service", timeout_key="users_timeout_ms", default_timeout_ms=1500)
    catalog = ctx.client("catalog-service", timeout_key="catalog_timeout_ms", default_timeout_ms=2000)
    cart = ctx.client("cart-service", timeout_key="cart_timeout_ms", default_timeout_ms=3000)
    orders = ctx.client("orders-service", timeout_key="orders_timeout_ms", default_timeout_ms=12000)
    ctx.require("users-service", "catalog-service", "cart-service", "orders-service")

    def limit(scope: str, ident: str, rps_key: str, burst_key: str) -> None:
        wait = buckets.take(f"{scope}:{ident}", float(ctx.cfg(rps_key)), float(ctx.cfg(burst_key)))
        if wait > 0:
            limited_total.labels(scope=scope).inc()
            raise ApiError(429, "rate_limited", "too many requests", headers={"Retry-After": str(max(1, round(wait)))})

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def public(request: Request) -> None:
        limit("ip", client_ip(request), "anon_rate_limit_rps", "anon_rate_limit_burst")

    def authenticate(request: Request) -> str:
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("bearer "):
            raise ApiError(401, "unauthenticated", "sign in first", headers={"WWW-Authenticate": "Bearer"})
        try:
            claims = jwt_decode(header[7:].strip(), key)
        except InvalidToken as exc:
            raise ApiError(401, "invalid_token", str(exc), headers={"WWW-Authenticate": "Bearer"}) from exc
        user_id = str(claims["sub"])
        req = tracing.current()
        if req is not None:
            req.user_ref = user_ref(user_id)
        limit("user", user_id, "rate_limit_rps", "rate_limit_burst")
        return user_id

    async def json_body(request: Request) -> dict:
        try:
            body = await request.json()
        except ValueError as exc:
            raise ApiError(400, "invalid_json", "request body must be JSON") from exc
        if not isinstance(body, dict):
            raise ApiError(400, "invalid_json", "request body must be a JSON object")
        return body

    async def forward(client, method: str, path: str, *, route: str, user_id: str | None = None, body: dict | None = None, params: dict | None = None, extra_headers: dict | None = None) -> Response:
        headers = dict(extra_headers or {})
        # The client's own X-User-Id is never forwarded: identity comes from the validated token only.
        if user_id:
            headers["X-User-Id"] = user_id
        try:
            resp = await client.request(method, path, json=body, params=params, headers=headers, route=route)
        except DependencyError as exc:
            if exc.status is None:
                raise
            data = exc.body if isinstance(exc.body, dict) else {}
            extra = {k: v for k, v in data.items() if k not in ("error", "message")}
            raise ApiError(exc.status, data.get("error", "upstream_error"), data.get("message", "upstream error"), **extra) from exc
        out = Response(content=resp.content, status_code=resp.status_code, media_type="application/json")
        if resp.headers.get("idempotent-replay"):
            out.headers["Idempotent-Replay"] = resp.headers["idempotent-replay"]
        return out

    # -- storefront

    @app.get("/", response_class=HTMLResponse)
    async def storefront():
        return HTMLResponse((STATIC / "index.html").read_text())

    # -- auth

    @app.post("/api/auth/login")
    async def login(request: Request):
        public(request)
        return await forward(users, "POST", "/internal/login", route="/internal/login", body=await json_body(request))

    @app.get("/api/me")
    async def me(request: Request):
        return await forward(users, "GET", "/internal/me", route="/internal/me", user_id=authenticate(request))

    # -- catalog (public)

    @app.get("/api/products")
    async def products(request: Request):
        public(request)
        params = {k: v for k, v in request.query_params.items() if k in PRODUCT_PARAMS}
        return await forward(catalog, "GET", "/internal/products", route="/internal/products", params=params)

    @app.get("/api/products/{product_id}")
    async def product(product_id: str, request: Request):
        public(request)
        return await forward(catalog, "GET", f"/internal/products/{product_id}", route="/internal/products/{id}")

    @app.get("/api/categories")
    async def categories(request: Request):
        public(request)
        return await forward(catalog, "GET", "/internal/categories", route="/internal/categories")

    # -- cart

    @app.get("/api/cart")
    async def get_cart(request: Request):
        return await forward(cart, "GET", "/internal/cart", route="/internal/cart", user_id=authenticate(request))

    @app.post("/api/cart/items")
    async def add_item(request: Request):
        user_id = authenticate(request)
        return await forward(cart, "POST", "/internal/cart/items", route="/internal/cart/items", user_id=user_id, body=await json_body(request))

    @app.delete("/api/cart/items/{item_id}")
    async def remove_item(item_id: str, request: Request):
        user_id = authenticate(request)
        return await forward(cart, "DELETE", f"/internal/cart/items/{item_id}", route="/internal/cart/items/{id}", user_id=user_id)

    # -- checkout and orders

    @app.post("/api/checkout")
    async def checkout(request: Request):
        user_id = authenticate(request)
        idempotency_key = request.headers.get("idempotency-key")
        if not idempotency_key:
            raise ApiError(400, "missing_idempotency_key", "Idempotency-Key header is required")
        return await forward(
            orders, "POST", "/internal/checkout", route="/internal/checkout", user_id=user_id,
            body=await json_body(request), extra_headers={"Idempotency-Key": idempotency_key},
        )

    @app.get("/api/orders")
    async def list_orders(request: Request):
        user_id = authenticate(request)
        params = {k: v for k, v in request.query_params.items() if k == "limit"}
        return await forward(orders, "GET", "/internal/orders", route="/internal/orders", user_id=user_id, params=params)

    @app.get("/api/orders/{order_id}")
    async def get_order(order_id: str, request: Request):
        return await forward(orders, "GET", f"/internal/orders/{order_id}", route="/internal/orders/{id}", user_id=authenticate(request))

    return app
