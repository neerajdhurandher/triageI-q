from __future__ import annotations

import time

from fastapi.responses import JSONResponse

from shopsphere_common.app import create_service_app
from shopsphere_common.clients import DependencyError
from shopsphere_common.errors import ApiError
from shopsphere_common.ids import new_id
from shopsphere_common.settings import Settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS shipments (
  id TEXT PRIMARY KEY, order_id TEXT UNIQUE NOT NULL, carrier TEXT NOT NULL, tracking_ref TEXT NOT NULL,
  status TEXT NOT NULL, created_at INTEGER NOT NULL
);
"""

FLAT_RATE_CENTS = {"standard": 499, "express": 1299}


def quote_for(item_count: int, speed: str) -> dict:
    base = FLAT_RATE_CENTS.get(speed, FLAT_RATE_CENTS["standard"])
    amount = base + max(0, item_count - 3) * 100
    return {"carrier": "Northwind Freight", "service": speed, "amount_cents": amount, "currency": "USD", "eta_days": 2 if speed == "express" else 5}


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env("shipping-service")
    app = create_service_app(settings, config_defaults={"carrier_timeout_ms": 1500})
    ctx = app.state.ctx
    db = ctx.add_db("shipping", pool_size=10)
    carrier = ctx.client("external-carrier", timeout_key="carrier_timeout_ms", default_timeout_ms=1500)
    ctx.require("external-carrier")

    @ctx.on_startup
    async def init() -> None:
        await db.init_schema(SCHEMA)

    @app.post("/internal/quotes")
    async def quotes(body: dict):
        items = int(body.get("item_count", 1))
        if items < 1:
            raise ApiError(400, "invalid_items", "item_count must be at least 1")
        return quote_for(items, str(body.get("speed", "standard")))

    @app.post("/internal/shipments", status_code=201)
    async def shipments(body: dict):
        order_id = body.get("order_id")
        if not order_id:
            raise ApiError(400, "invalid_order", "order_id is required")
        async with db.connection() as conn:
            existing = await conn.fetchone("SELECT id, carrier, tracking_ref, status FROM shipments WHERE order_id = ?", (order_id,))
        if existing:
            return JSONResponse({"shipment_id": existing["id"], **{k: existing[k] for k in ("carrier", "tracking_ref", "status")}, "replayed": True}, status_code=200)
        try:
            resp = await carrier.request("POST", "/shipments", json={"order_id": order_id, "item_count": body.get("item_count")}, route="/carrier/shipments")
        except DependencyError as exc:
            ctx.log.error(f"Carrier booking failed for order {order_id}", logger="shipping.shipments", exc=exc, order_id=order_id)
            raise
        data = resp.json()
        shipment_id = new_id("shp", 10)
        async with db.connection() as conn:
            await conn.execute(
                "INSERT OR IGNORE INTO shipments (id, order_id, carrier, tracking_ref, status, created_at) VALUES (?,?,?,?,?,?)",
                (shipment_id, order_id, data["carrier"], data["tracking_ref"], "BOOKED", int(time.time())),
            )
        ctx.log.info(f"Shipment booked for order {order_id}", logger="shipping.shipments", order_id=order_id)
        return {"shipment_id": shipment_id, "carrier": data["carrier"], "tracking_ref": data["tracking_ref"], "status": "BOOKED", "replayed": False}

    return app
