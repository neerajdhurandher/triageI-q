from __future__ import annotations

import asyncio
import json
import time

from fastapi.responses import JSONResponse

from shopsphere_common.app import create_service_app
from shopsphere_common.errors import ApiError
from shopsphere_common.ids import new_id
from shopsphere_common.settings import Settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
  id TEXT PRIMARY KEY, channel TEXT NOT NULL, recipient_ref TEXT NOT NULL, template TEXT NOT NULL,
  payload TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL, sent_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_notif_status ON outbox (status, created_at);
"""

CHANNELS = {"email", "sms"}


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env("notifications-service")
    app = create_service_app(
        settings, config_defaults={"worker_enabled": True, "send_delay_ms": 100, "worker_batch_size": 10}
    )
    ctx = app.state.ctx
    db = ctx.add_db("notifications", pool_size=10, shared=False)
    depth = ctx.metrics.gauge("notification_queue_depth", "Notifications waiting to be sent")
    sent_total = ctx.metrics.counter("notifications_sent_total", "Notifications written to the fake outbox", ["channel"])

    @ctx.on_startup
    async def init() -> None:
        await db.init_schema(SCHEMA)
        ctx.spawn(worker())

    async def refresh_depth() -> int:
        async with db.connection() as conn:
            n = (await conn.fetchone("SELECT COUNT(*) AS n FROM outbox WHERE status = 'QUEUED'"))["n"]
        depth.set(n)
        return n

    async def worker() -> None:
        """Delivers queued notifications to the fake outbox. Nothing leaves the process."""
        while True:
            await asyncio.sleep(0.5)
            try:
                await refresh_depth()
                if not ctx.cfg("worker_enabled"):
                    continue
                async with db.connection() as conn:
                    rows = await conn.fetchall(
                        "SELECT id, channel FROM outbox WHERE status = 'QUEUED' ORDER BY created_at LIMIT ?",
                        (int(ctx.cfg("worker_batch_size")),),
                    )
                    for row in rows:
                        ctx.faults.check("notifications.send")
                        await asyncio.sleep(float(ctx.cfg("send_delay_ms")) / 1000)
                        await conn.execute(
                            "UPDATE outbox SET status = 'SENT', attempts = attempts + 1, sent_at = ? WHERE id = ?",
                            (int(time.time()), row["id"]),
                        )
                        sent_total.labels(channel=row["channel"]).inc()
            except Exception as exc:  # noqa: BLE001
                ctx.log.error("Notification worker failed", logger="notifications.worker", exc=exc)
                await asyncio.sleep(2.0)

    @app.post("/internal/notifications", status_code=202)
    async def enqueue(body: dict):
        channel = body.get("channel", "email")
        if channel not in CHANNELS or not body.get("template") or not body.get("recipient_ref"):
            raise ApiError(400, "invalid_notification", "channel (email|sms), template and recipient_ref are required")
        notification_id = new_id("ntf", 10)
        async with db.connection() as conn:
            await conn.execute(
                "INSERT INTO outbox (id, channel, recipient_ref, template, payload, status, created_at) VALUES (?,?,?,?,?,?,?)",
                (notification_id, channel, body["recipient_ref"], body["template"], json.dumps(body.get("data", {})), "QUEUED", int(time.time())),
            )
        return JSONResponse({"id": notification_id, "status": "QUEUED"}, status_code=202)

    @app.get("/internal/notifications")
    async def recent(limit: int = 20):
        async with db.connection() as conn:
            rows = await conn.fetchall(
                "SELECT id, channel, recipient_ref, template, status, created_at, sent_at FROM outbox ORDER BY created_at DESC LIMIT ?",
                (min(limit, 100),),
            )
        return {"notifications": rows}

    return app
