from __future__ import annotations

import time

from fastapi import Header

from shopsphere_common.app import create_service_app
from shopsphere_common.errors import ApiError
from shopsphere_common.ids import new_id
from shopsphere_common.settings import Settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS carts (
  id TEXT PRIMARY KEY, user_id TEXT UNIQUE NOT NULL, updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS cart_items (
  id TEXT PRIMARY KEY, cart_id TEXT NOT NULL, product_id TEXT NOT NULL, name TEXT NOT NULL,
  unit_price_cents INTEGER NOT NULL, qty INTEGER NOT NULL, added_at INTEGER NOT NULL,
  UNIQUE (cart_id, product_id)
);
"""

MAX_LINE_QTY = 10
MAX_LINES = 20


def price_cart(items: list[dict], tax_rate_bps: int) -> dict:
    """Integer-cent pricing from the price snapshot taken when each item was added."""
    subtotal = sum(i["unit_price_cents"] * i["qty"] for i in items)
    tax = (subtotal * tax_rate_bps + 5000) // 10000
    return {
        "item_count": sum(i["qty"] for i in items),
        "subtotal_cents": subtotal,
        "tax_cents": tax,
        "total_cents": subtotal + tax,
        "currency": "USD",
    }


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env("cart-service")
    app = create_service_app(
        settings,
        config_defaults={
            "catalog_timeout_ms": 800,
            "catalog_retries": 1,
            "inventory_timeout_ms": 800,
            "inventory_retries": 1,
            "tax_rate_bps": 800,
        },
    )
    ctx = app.state.ctx
    db = ctx.add_db("cart", pool_size=20)
    catalog = ctx.client("catalog-service", timeout_key="catalog_timeout_ms", retries_key="catalog_retries", default_timeout_ms=800, default_retries=1)
    inventory = ctx.client("inventory-service", timeout_key="inventory_timeout_ms", retries_key="inventory_retries", default_timeout_ms=800, default_retries=1)
    ctx.require("catalog-service", "inventory-service")

    @ctx.on_startup
    async def init() -> None:
        await db.init_schema(SCHEMA)

    def uid(x_user_id: str | None) -> str:
        if not x_user_id:
            raise ApiError(401, "unauthenticated", "missing user")
        return x_user_id

    async def view(conn, user_id: str) -> dict:
        cart = await conn.fetchone("SELECT id FROM carts WHERE user_id = ?", (user_id,))
        items = []
        if cart:
            items = await conn.fetchall(
                "SELECT id, product_id, name, unit_price_cents, qty FROM cart_items WHERE cart_id = ? ORDER BY added_at", (cart["id"],)
            )
        return {"cart_id": cart["id"] if cart else None, "items": items, **price_cart(items, int(ctx.cfg("tax_rate_bps")))}

    @app.get("/internal/cart")
    async def get_cart(x_user_id: str | None = Header(default=None)):
        async with db.connection() as conn:
            return await view(conn, uid(x_user_id))

    @app.post("/internal/cart/items", status_code=201)
    async def add_item(body: dict, x_user_id: str | None = Header(default=None)):
        user_id = uid(x_user_id)
        product_id = str(body.get("product_id", ""))
        qty = int(body.get("qty", 1))
        if not product_id or not 1 <= qty <= MAX_LINE_QTY:
            raise ApiError(400, "invalid_item", f"product_id and qty 1-{MAX_LINE_QTY} are required")

        resp = await catalog.request(
            "GET", f"/internal/products/{product_id}", params={"with_stock": "false"}, route="/internal/products/{id}"
        )
        if resp.status_code == 404:
            raise ApiError(404, "product_not_found", "product not found")
        product = resp.json()

        async with db.connection() as conn:
            cart = await conn.fetchone("SELECT id FROM carts WHERE user_id = ?", (user_id,))
            existing = None
            if cart:
                existing = await conn.fetchone("SELECT id, qty FROM cart_items WHERE cart_id = ? AND product_id = ?", (cart["id"], product_id))
        wanted = qty + (existing["qty"] if existing else 0)
        if wanted > MAX_LINE_QTY:
            raise ApiError(409, "quantity_limit", f"at most {MAX_LINE_QTY} per item")

        stock = await inventory.request("GET", f"/internal/stock/{product_id}", route="/internal/stock/{id}")
        if stock.status_code == 200 and stock.json()["available"] < wanted:
            raise ApiError(409, "out_of_stock", "not enough stock", product_id=product_id)

        now = int(time.time())
        async with db.connection() as conn:
            def upsert(c):
                row = c.execute("SELECT id FROM carts WHERE user_id = ?", (user_id,)).fetchone()
                cart_id = row["id"] if row else new_id("crt", 10)
                if not row:
                    c.execute("INSERT INTO carts (id, user_id, updated_at) VALUES (?,?,?)", (cart_id, user_id, now))
                else:
                    c.execute("UPDATE carts SET updated_at = ? WHERE id = ?", (now, cart_id))
                lines = c.execute("SELECT COUNT(*) AS n FROM cart_items WHERE cart_id = ?", (cart_id,)).fetchone()["n"]
                line = c.execute("SELECT id, qty FROM cart_items WHERE cart_id = ? AND product_id = ?", (cart_id, product_id)).fetchone()
                if line is None and lines >= MAX_LINES:
                    return False
                if line:
                    c.execute(
                        "UPDATE cart_items SET qty = qty + ?, unit_price_cents = ?, name = ? WHERE id = ?",
                        (qty, product["price_cents"], product["name"], line["id"]),
                    )
                else:
                    c.execute(
                        "INSERT INTO cart_items (id, cart_id, product_id, name, unit_price_cents, qty, added_at) VALUES (?,?,?,?,?,?,?)",
                        (new_id("itm", 10), cart_id, product_id, product["name"], product["price_cents"], qty, now),
                    )
                return True

            if not await conn.run_tx(upsert):
                raise ApiError(409, "cart_full", f"at most {MAX_LINES} different items")
            result = await view(conn, user_id)
        ctx.log.info("Item added to cart", cart_id=result["cart_id"], product_id=product_id)
        return result

    @app.delete("/internal/cart/items/{item_id}")
    async def remove_item(item_id: str, x_user_id: str | None = Header(default=None)):
        user_id = uid(x_user_id)
        async with db.connection() as conn:
            removed = await conn.execute(
                "DELETE FROM cart_items WHERE id = ? AND cart_id IN (SELECT id FROM carts WHERE user_id = ?)", (item_id, user_id)
            )
            if not removed:
                raise ApiError(404, "item_not_found", "cart item not found")
            return await view(conn, user_id)

    @app.post("/internal/cart/clear")
    async def clear_cart(x_user_id: str | None = Header(default=None)):
        user_id = uid(x_user_id)
        async with db.connection() as conn:
            await conn.execute("DELETE FROM cart_items WHERE cart_id IN (SELECT id FROM carts WHERE user_id = ?)", (user_id,))
            return await view(conn, user_id)

    return app
