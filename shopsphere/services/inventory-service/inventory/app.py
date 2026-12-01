from __future__ import annotations

import asyncio
import time

from fastapi import Response

from shopsphere_common import seed
from shopsphere_common.app import create_service_app
from shopsphere_common.errors import ApiError
from shopsphere_common.ids import new_id
from shopsphere_common.settings import Settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS stock (
  product_id TEXT PRIMARY KEY, on_hand INTEGER NOT NULL, reserved INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS reservations (
  id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE, status TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS reservation_items (
  reservation_id TEXT NOT NULL, product_id TEXT NOT NULL, qty INTEGER NOT NULL, PRIMARY KEY (reservation_id, product_id)
);
CREATE INDEX IF NOT EXISTS idx_reservations_status ON reservations (status, expires_at);
"""


def _items_of(c, reservation_id: str) -> list[tuple[str, int]]:
    return [(r["product_id"], r["qty"]) for r in c.execute("SELECT product_id, qty FROM reservation_items WHERE reservation_id = ?", (reservation_id,))]


def reserve(c, key: str | None, items: list[dict], ttl_s: int):
    """Atomic hold of stock. Returns (outcome, reservation_id, unavailable_product_ids)."""
    if key:
        existing = c.execute("SELECT id, status FROM reservations WHERE idempotency_key = ?", (key,)).fetchone()
        if existing:
            return "replayed", existing["id"], []
    missing = []
    for item in items:
        row = c.execute("SELECT on_hand - reserved AS available FROM stock WHERE product_id = ?", (item["product_id"],)).fetchone()
        if row is None or row["available"] < item["qty"]:
            missing.append(item["product_id"])
    if missing:
        return "insufficient", None, missing
    now = int(time.time())
    reservation_id = new_id("rsv", 10)
    c.execute(
        "INSERT INTO reservations (id, idempotency_key, status, created_at, expires_at) VALUES (?,?,?,?,?)",
        (reservation_id, key, "HELD", now, now + ttl_s),
    )
    for item in items:
        c.execute("UPDATE stock SET reserved = reserved + ? WHERE product_id = ?", (item["qty"], item["product_id"]))
        c.execute("INSERT INTO reservation_items (reservation_id, product_id, qty) VALUES (?,?,?)", (reservation_id, item["product_id"], item["qty"]))
    return "reserved", reservation_id, []


def commit(c, reservation_id: str):
    row = c.execute("SELECT status FROM reservations WHERE id = ?", (reservation_id,)).fetchone()
    if row is None:
        return "not_found"
    if row["status"] == "COMMITTED":
        return "already"
    if row["status"] != "HELD":
        return "conflict"
    for product_id, qty in _items_of(c, reservation_id):
        c.execute("UPDATE stock SET on_hand = on_hand - ?, reserved = reserved - ? WHERE product_id = ?", (qty, qty, product_id))
    c.execute("UPDATE reservations SET status = 'COMMITTED' WHERE id = ?", (reservation_id,))
    return "committed"


def release(c, reservation_id: str, final_status: str = "RELEASED"):
    row = c.execute("SELECT status FROM reservations WHERE id = ?", (reservation_id,)).fetchone()
    if row is None:
        return "not_found"
    if row["status"] in ("RELEASED", "EXPIRED"):
        return "already"
    if row["status"] != "HELD":
        return "conflict"
    for product_id, qty in _items_of(c, reservation_id):
        c.execute("UPDATE stock SET reserved = reserved - ? WHERE product_id = ?", (qty, product_id))
    c.execute("UPDATE reservations SET status = ? WHERE id = ?", (final_status, reservation_id))
    return "released"


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env("inventory-service")
    app = create_service_app(
        settings,
        config_defaults={
            "db_pool_size": 20,
            "db_query_ms": 80,
            "db_acquire_timeout_ms": 1000,
            "reservation_ttl_s": 300,
            "auto_restock": True,
            "restock_interval_s": 60,
        },
    )
    ctx = app.state.ctx
    db = ctx.add_db(
        "inventory", pool_size_key="db_pool_size", latency_key="db_query_ms", acquire_timeout_key="db_acquire_timeout_ms"
    )
    reservations_total = ctx.metrics.counter("inventory_reservations_total", "Stock reservation outcomes", ["outcome"])

    @ctx.on_startup
    async def init() -> None:
        await db.init_schema(SCHEMA)
        async with db.connection(timeout_s=5) as conn:
            if (await conn.fetchone("SELECT COUNT(*) AS n FROM stock"))["n"] == 0:
                rows = [(p["id"], p["on_hand"]) for p in seed.products(settings.sim_seed)]
                await conn.run_tx(lambda c: c.executemany("INSERT OR IGNORE INTO stock (product_id, on_hand) VALUES (?,?)", rows))
        ctx.spawn(maintenance())

    async def maintenance() -> None:
        """Expires stale holds and restocks low items so synthetic traffic does not drain the catalog."""
        while True:
            await asyncio.sleep(float(ctx.cfg("restock_interval_s")))
            try:
                async with db.connection(timeout_s=5) as conn:
                    def sweep(c):
                        now = int(time.time())
                        ids = [r["id"] for r in c.execute("SELECT id FROM reservations WHERE status = 'HELD' AND expires_at < ?", (now,))]
                        for rid in ids:
                            release(c, rid, "EXPIRED")
                        if ctx.cfg("auto_restock"):
                            c.execute("UPDATE stock SET on_hand = on_hand + 100 WHERE on_hand - reserved < 5")
                        return len(ids)

                    expired = await conn.run_tx(sweep)
                if expired:
                    reservations_total.labels(outcome="expired").inc(expired)
            except Exception as exc:  # noqa: BLE001
                ctx.log.error("Inventory maintenance failed", exc=exc)

    @app.post("/internal/reservations", status_code=201)
    async def create_reservation(body: dict, response: Response):
        items = body.get("items") or []
        if not items or any(int(i.get("qty", 0)) < 1 for i in items):
            raise ApiError(400, "invalid_items", "items with qty >= 1 are required")
        try:
            async with db.connection() as conn:
                outcome, rid, missing = await conn.run_tx(
                    lambda c: reserve(c, body.get("idempotency_key"), items, int(ctx.cfg("reservation_ttl_s")))
                )
        except Exception:
            reservations_total.labels(outcome="error").inc()
            raise
        reservations_total.labels(outcome=outcome).inc()
        if outcome == "insufficient":
            raise ApiError(409, "stock_unavailable", "insufficient stock", product_ids=missing)
        if outcome == "replayed":
            response.status_code = 200
        return {"id": rid, "status": "HELD"}

    @app.post("/internal/reservations/{reservation_id}/commit")
    async def commit_reservation(reservation_id: str):
        async with db.connection() as conn:
            outcome = await conn.run_tx(lambda c: commit(c, reservation_id))
        if outcome == "not_found":
            raise ApiError(404, "reservation_not_found", "reservation not found")
        if outcome == "conflict":
            raise ApiError(409, "reservation_not_held", "reservation is not held")
        if outcome == "committed":
            reservations_total.labels(outcome="committed").inc()
        return {"id": reservation_id, "status": "COMMITTED"}

    @app.post("/internal/reservations/{reservation_id}/release")
    async def release_reservation(reservation_id: str):
        async with db.connection() as conn:
            outcome = await conn.run_tx(lambda c: release(c, reservation_id))
        if outcome == "not_found":
            raise ApiError(404, "reservation_not_found", "reservation not found")
        if outcome == "conflict":
            raise ApiError(409, "reservation_committed", "reservation already committed")
        if outcome == "released":
            reservations_total.labels(outcome="released").inc()
        return {"id": reservation_id, "status": "RELEASED"}

    def _view(row: dict) -> dict:
        return {
            "product_id": row["product_id"],
            "on_hand": row["on_hand"],
            "reserved": row["reserved"],
            "available": row["on_hand"] - row["reserved"],
        }

    @app.get("/internal/stock")
    async def stock_batch(ids: str):
        wanted = [i for i in ids.split(",") if i][:100]
        if not wanted:
            return {"stock": {}}
        marks = ",".join("?" * len(wanted))
        async with db.connection() as conn:
            rows = await conn.fetchall(f"SELECT product_id, on_hand, reserved FROM stock WHERE product_id IN ({marks})", wanted)
        return {"stock": {r["product_id"]: _view(r) for r in rows}}

    @app.get("/internal/stock/{product_id}")
    async def stock_one(product_id: str):
        async with db.connection() as conn:
            row = await conn.fetchone("SELECT product_id, on_hand, reserved FROM stock WHERE product_id = ?", (product_id,))
        if row is None:
            raise ApiError(404, "product_not_found", "unknown product")
        return _view(row)

    return app
