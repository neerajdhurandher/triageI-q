"""Simulated payment provider (external-psp) and carrier (external-carrier). A vendor system:
it ships no logs to humio and shows degradation to the rest of ShopSphere only as slow or failing responses."""

from __future__ import annotations

import asyncio
import random

from fastapi.responses import JSONResponse

from shopsphere_common.app import create_service_app
from shopsphere_common.ids import new_id
from shopsphere_common.settings import Settings

DECLINE_REASONS = ["insufficient_funds", "card_expired", "do_not_honor"]


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env("external-sim")
    app = create_service_app(
        settings,
        config_defaults={"psp_latency_ms": 120, "psp_decline_rate": 0.03, "carrier_latency_ms": 150},
        ship_logs=False,
    )
    ctx = app.state.ctx
    rng = random.Random(settings.sim_seed)
    latency_rng = random.Random(f"{settings.sim_seed}:latency")

    async def pause(key: str) -> None:
        base = float(ctx.cfg(key)) / 1000
        await asyncio.sleep(base * latency_rng.uniform(0.6, 1.6))

    @app.post("/psp/charges")
    async def psp_charge(body: dict):
        await pause("psp_latency_ms")
        declined = body.get("simulate") == "decline" or rng.random() < float(ctx.cfg("psp_decline_rate"))
        if declined:
            return JSONResponse({"status": "declined", "reason": rng.choice(DECLINE_REASONS)}, status_code=402)
        return {"status": "approved", "psp_ref": new_id("psp", 12), "amount_cents": body.get("amount_cents")}

    @app.post("/psp/refunds")
    async def psp_refund(body: dict):
        await pause("psp_latency_ms")
        return {"status": "refunded", "refund_ref": new_id("rfd", 12), "psp_ref": body.get("psp_ref")}

    @app.post("/carrier/shipments", status_code=201)
    async def carrier_shipment(body: dict):
        await pause("carrier_latency_ms")
        return {"carrier": "Northwind Freight", "tracking_ref": new_id("TRK", 12), "order_id": body.get("order_id")}

    return app
