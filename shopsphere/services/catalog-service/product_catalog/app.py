from __future__ import annotations

import asyncio
import time

from fastapi import Query

from shopsphere_common import seed
from shopsphere_common.app import create_service_app
from shopsphere_common.clients import DependencyError
from shopsphere_common.errors import ApiError
from shopsphere_common.settings import Settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS categories (id TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS products (
  id TEXT PRIMARY KEY, sku TEXT UNIQUE NOT NULL, name TEXT NOT NULL, category_id TEXT NOT NULL, description TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS prices (
  product_id TEXT PRIMARY KEY, amount_cents INTEGER NOT NULL, currency TEXT NOT NULL DEFAULT 'USD',
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

CACHE_FLAG = "catalog.search_cache"


def stock_badge(available: int | None) -> str:
    if available is None:
        return "unknown"
    if available <= 0:
        return "out_of_stock"
    return "low_stock" if available < 10 else "in_stock"


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env("catalog-service")
    app = create_service_app(
        settings,
        config_defaults={
            "search_cache_ttl_s": 300,
            "search_uncached_cost_ms": 350,
            "inventory_timeout_ms": 800,
            "inventory_retries": 0,
        },
        flag_defaults={CACHE_FLAG: True},
    )
    ctx = app.state.ctx
    db = ctx.add_db("catalog", pool_size=20)
    inventory = ctx.client(
        "inventory-service", timeout_key="inventory_timeout_ms", retries_key="inventory_retries", default_timeout_ms=800
    )
    cache_total = ctx.metrics.counter("catalog_search_cache_total", "Search cache lookups", ["result"])
    cache: dict[tuple, tuple[float, dict]] = {}

    @ctx.on_startup
    async def init() -> None:
        await db.init_schema(SCHEMA)
        async with db.connection(timeout_s=5) as conn:
            if (await conn.fetchone("SELECT COUNT(*) AS n FROM products"))["n"] == 0:
                items = seed.products(settings.sim_seed)

                def load(c):
                    c.executemany("INSERT OR IGNORE INTO categories (id, name) VALUES (?,?)", seed.CATEGORIES)
                    c.executemany(
                        "INSERT OR IGNORE INTO products (id, sku, name, category_id, description) VALUES (?,?,?,?,?)",
                        [(p["id"], p["sku"], p["name"], p["category_id"], p["description"]) for p in items],
                    )
                    c.executemany(
                        "INSERT OR IGNORE INTO prices (product_id, amount_cents) VALUES (?,?)",
                        [(p["id"], p["price_cents"]) for p in items],
                    )

                await conn.run_tx(load)

    async def stock_for(product_ids: list[str]) -> dict[str, int | None]:
        if not product_ids:
            return {}
        try:
            resp = await inventory.request(
                "GET", "/internal/stock", params={"ids": ",".join(product_ids)}, route="/internal/stock"
            )
            data = resp.json().get("stock", {})
            return {pid: (data[pid]["available"] if pid in data else None) for pid in product_ids}
        except DependencyError:
            ctx.log.warn("Stock badges unavailable, serving products without stock")
            return {pid: None for pid in product_ids}

    async def search(q: str, category: str | None, page: int, page_size: int) -> dict:
        # The uncached path models an index scan, which is what the search cache normally hides.
        await asyncio.sleep(float(ctx.cfg("search_uncached_cost_ms")) / 1000)
        where, params = [], []
        if q:
            where.append("(p.name LIKE ? OR p.description LIKE ?)")
            params += [f"%{q}%", f"%{q}%"]
        if category:
            where.append("p.category_id = ?")
            params.append(category)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        async with db.connection() as conn:
            total = (await conn.fetchone(f"SELECT COUNT(*) AS n FROM products p {clause}", params))["n"]
            rows = await conn.fetchall(
                f"""SELECT p.id, p.sku, p.name, p.category_id, pr.amount_cents AS price_cents, pr.currency
                    FROM products p JOIN prices pr ON pr.product_id = p.id {clause}
                    ORDER BY p.name LIMIT ? OFFSET ?""",
                params + [page_size, (page - 1) * page_size],
            )
        return {"items": rows, "page": page, "page_size": page_size, "total": total}

    @app.get("/internal/products")
    async def list_products(
        q: str = "", category: str | None = None, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100)
    ):
        key = (q.lower(), category, page, page_size)
        now = time.monotonic()
        result = None
        if ctx.flag(CACHE_FLAG):
            hit = cache.get(key)
            if hit and hit[0] > now:
                cache_total.labels(result="hit").inc()
                result = hit[1]
            else:
                cache_total.labels(result="miss").inc()
        else:
            cache_total.labels(result="bypass").inc()
        if result is None:
            result = await search(q, category, page, page_size)
            if ctx.flag(CACHE_FLAG):
                if len(cache) > 1000:
                    cache.clear()
                cache[key] = (now + float(ctx.cfg("search_cache_ttl_s")), result)
        stock = await stock_for([p["id"] for p in result["items"]])
        items = [{**p, "stock": stock_badge(stock.get(p["id"]))} for p in result["items"]]
        return {**result, "items": items}

    @app.get("/internal/products/{product_id}")
    async def get_product(product_id: str, with_stock: bool = True):
        async with db.connection() as conn:
            row = await conn.fetchone(
                """SELECT p.id, p.sku, p.name, p.description, p.category_id, pr.amount_cents AS price_cents, pr.currency
                   FROM products p JOIN prices pr ON pr.product_id = p.id WHERE p.id = ?""",
                (product_id,),
            )
        if row is None:
            raise ApiError(404, "product_not_found", "product not found")
        if with_stock:
            row["stock"] = stock_badge((await stock_for([product_id]))[product_id])
        return row

    @app.get("/internal/categories")
    async def categories():
        async with db.connection() as conn:
            return {"categories": await conn.fetchall("SELECT id, name FROM categories ORDER BY name")}

    return app
