from __future__ import annotations

import asyncio
import hashlib
import json
import time

from fastapi import Header
from fastapi.responses import JSONResponse

from shopsphere_common.app import create_service_app
from shopsphere_common.clients import DependencyError, DependencyTimeoutError
from shopsphere_common.errors import ApiError
from shopsphere_common.ids import new_id, user_ref
from shopsphere_common.settings import Settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL, status TEXT NOT NULL, subtotal_cents INTEGER NOT NULL, tax_cents INTEGER NOT NULL,
  shipping_cents INTEGER NOT NULL, total_cents INTEGER NOT NULL, currency TEXT NOT NULL, payment_method TEXT NOT NULL,
  charge_id TEXT, reservation_id TEXT, shipment_id TEXT, fulfilment_attempts INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_user ON orders (user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders (status, updated_at);
CREATE TABLE IF NOT EXISTS order_items (
  order_id TEXT NOT NULL, product_id TEXT NOT NULL, name TEXT NOT NULL, unit_price_cents INTEGER NOT NULL, qty INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency_keys (
  key TEXT PRIMARY KEY, user_id TEXT NOT NULL, request_hash TEXT NOT NULL, status TEXT NOT NULL,
  response_status INTEGER, response_body TEXT, order_id TEXT, created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
  id TEXT PRIMARY KEY, order_id TEXT NOT NULL, user_id TEXT NOT NULL, topic TEXT NOT NULL, payload TEXT NOT NULL,
  status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at INTEGER NOT NULL, created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox (status, next_attempt_at);
"""

FLAT_SHIPPING_CENTS = 499


class CheckoutError(ApiError):
    """A checkout failure with the `checkout_attempts_total` outcome it should be counted under."""

    def __init__(self, status: int, code: str, message: str, outcome: str, **extra):
        super().__init__(status, code, message, **extra)
        self.outcome = outcome


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env("orders-service")
    app = create_service_app(
        settings,
        config_defaults={
            "cart_timeout_ms": 1500,
            "cart_retries": 0,
            "inventory_timeout_ms": 1000,
            "inventory_retries": 2,
            "payments_timeout_ms": 3000,
            "payments_retries": 1,
            "shipping_timeout_ms": 2000,
            "notifications_timeout_ms": 1000,
            "db_pool_size": 20,
            "db_acquire_timeout_ms": 2000,
            "fulfilment_retry_interval_s": 15,
            "fulfilment_max_attempts": 10,
            "outbox_interval_s": 2,
        },
    )
    ctx = app.state.ctx
    db = ctx.add_db("orders", pool_size_key="db_pool_size", acquire_timeout_key="db_acquire_timeout_ms")
    checkout_total = ctx.metrics.counter("checkout_attempts_total", "Checkout outcomes", ["outcome"])

    cart = ctx.client("cart-service", timeout_key="cart_timeout_ms", retries_key="cart_retries", default_timeout_ms=1500)
    inventory = ctx.client("inventory-service", timeout_key="inventory_timeout_ms", retries_key="inventory_retries", default_timeout_ms=1000, default_retries=2)
    payments = ctx.client("payments-service", timeout_key="payments_timeout_ms", retries_key="payments_retries", default_timeout_ms=3000, default_retries=1)
    shipping = ctx.client("shipping-service", timeout_key="shipping_timeout_ms", default_timeout_ms=2000)
    notifications = ctx.client("notifications-service", timeout_key="notifications_timeout_ms", default_timeout_ms=1000)
    ctx.require("cart-service", "inventory-service", "payments-service", "shipping-service")

    @ctx.on_startup
    async def init() -> None:
        await db.init_schema(SCHEMA)
        ctx.spawn(fulfilment_retry_loop())
        ctx.spawn(outbox_loop())

    # -- helpers

    def order_view(order: dict, items: list[dict]) -> dict:
        return {
            "id": order["id"],
            "status": order["status"],
            "subtotal_cents": order["subtotal_cents"],
            "tax_cents": order["tax_cents"],
            "shipping_cents": order["shipping_cents"],
            "total_cents": order["total_cents"],
            "currency": order["currency"],
            "payment_method": order["payment_method"],
            "charge_id": order["charge_id"],
            "shipment_id": order["shipment_id"],
            "created_at": order["created_at"],
            "items": items,
        }

    async def release_stock(reservation_id: str, order_id: str) -> None:
        try:
            await inventory.request("POST", f"/internal/reservations/{reservation_id}/release", route="/internal/reservations/{id}/release")
        except DependencyError as exc:
            ctx.log.error(f"Could not release reservation for order {order_id}", logger="orders.checkout", exc=exc, order_id=order_id)

    async def refund_charge(charge_id: str, order_id: str) -> None:
        try:
            await payments.request("POST", "/internal/refunds", json={"charge_id": charge_id, "reason": "order_write_failed"}, route="/internal/refunds")
        except DependencyError as exc:
            ctx.log.error(f"Could not refund charge for order {order_id}", logger="orders.checkout", exc=exc, order_id=order_id)

    async def book_shipment(order_id: str, item_count: int) -> dict | None:
        try:
            resp = await shipping.request("POST", "/internal/shipments", json={"order_id": order_id, "item_count": item_count}, route="/internal/shipments")
            return resp.json()
        except DependencyError:
            return None

    # -- checkout

    @app.post("/internal/checkout", status_code=201)
    async def checkout(
        body: dict,
        idempotency_key: str | None = Header(default=None),
        x_user_id: str | None = Header(default=None),
    ):
        if not idempotency_key:
            raise ApiError(400, "missing_idempotency_key", "Idempotency-Key header is required")
        if not x_user_id:
            raise ApiError(401, "unauthenticated", "missing user")
        payment = body.get("payment") or {}
        if payment.get("method") not in ("card", "wallet"):
            raise ApiError(400, "invalid_payment", "payment.method must be card or wallet")
        request_hash = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        now = int(time.time())

        def claim(c):
            row = c.execute("SELECT * FROM idempotency_keys WHERE key = ?", (idempotency_key,)).fetchone()
            if row is None:
                c.execute(
                    "INSERT INTO idempotency_keys (key, user_id, request_hash, status, created_at) VALUES (?,?,?,?,?)",
                    (idempotency_key, x_user_id, request_hash, "IN_PROGRESS", now),
                )
                return "claimed", None
            if row["user_id"] != x_user_id or row["request_hash"] != request_hash:
                return "conflict", None
            if row["status"] == "DONE":
                return "replay", dict(row)
            if row["status"] == "FAILED":
                c.execute("UPDATE idempotency_keys SET status = 'IN_PROGRESS' WHERE key = ?", (idempotency_key,))
                return "claimed", None
            return "in_progress", None

        async with db.connection() as conn:
            state, stored = await conn.run_tx(claim)
        if state == "conflict":
            raise ApiError(422, "idempotency_key_reuse", "Idempotency-Key was used with a different request")
        if state == "in_progress":
            raise ApiError(409, "request_in_progress", "a request with this Idempotency-Key is still running")
        if state == "replay":
            return JSONResponse(json.loads(stored["response_body"]), status_code=stored["response_status"], headers={"Idempotent-Replay": "true"})

        outcome = "error"
        try:
            result = await run_checkout(body, payment, idempotency_key, x_user_id)
            outcome = "success"
            await finish_key(idempotency_key, "DONE", 201, result)
            return result
        except CheckoutError as exc:
            outcome = exc.outcome
            await finish_key(idempotency_key, "DONE" if exc.status < 500 else "FAILED", exc.status, {"error": exc.code, "message": exc.message, **exc.extra})
            raise
        except BaseException:
            await finish_key(idempotency_key, "FAILED", 500, {"error": "internal_error", "message": "internal error"})
            raise
        finally:
            checkout_total.labels(outcome=outcome).inc()

    async def finish_key(key: str, status: str, response_status: int, response_body: dict) -> None:
        try:
            async with db.connection() as conn:
                await conn.execute(
                    "UPDATE idempotency_keys SET status = ?, response_status = ?, response_body = ? WHERE key = ?",
                    (status, response_status, json.dumps(response_body), key),
                )
        except Exception as exc:  # noqa: BLE001 - never mask the checkout result
            ctx.log.error("Could not store checkout result", logger="orders.checkout", exc=exc)

    async def run_checkout(body: dict, payment: dict, key: str, user_id: str) -> dict:
        resp = await cart.request("GET", "/internal/cart", headers={"X-User-Id": user_id}, route="/internal/cart")
        shopping = resp.json()
        if not shopping["items"]:
            raise CheckoutError(400, "empty_cart", "cart is empty", outcome="error")

        shipping_cents = FLAT_SHIPPING_CENTS
        try:
            quote = await shipping.request(
                "POST", "/internal/quotes", json={"item_count": shopping["item_count"], "speed": body.get("shipping_speed", "standard")}, route="/internal/quotes"
            )
            shipping_cents = quote.json()["amount_cents"]
        except DependencyError:
            ctx.log.warn("Shipping quote unavailable, using flat rate")
        total = shopping["total_cents"] + shipping_cents
        order_id = new_id("ord", 8)

        # 1. reserve stock
        try:
            held = await inventory.request(
                "POST", "/internal/reservations",
                json={"idempotency_key": key, "items": [{"product_id": i["product_id"], "qty": i["qty"]} for i in shopping["items"]]},
                route="/internal/reservations",
            )
        except DependencyError as exc:
            status = 504 if isinstance(exc, DependencyTimeoutError) else 502
            ctx.log.error(f"Stock reservation failed for order {order_id}", logger="orders.checkout", exc=exc, order_id=order_id)
            raise CheckoutError(status, "inventory_unavailable", "inventory is unavailable", outcome="error") from exc
        if held.status_code == 409:
            raise CheckoutError(409, "stock_unavailable", "some items are out of stock", outcome="stock_unavailable", product_ids=held.json().get("product_ids", []))
        if held.status_code >= 400:
            raise CheckoutError(502, "inventory_error", "inventory rejected the reservation", outcome="error")
        reservation_id = held.json()["id"]

        # 2. charge, with the checkout key so the single retry cannot double charge
        try:
            paid = await payments.request(
                "POST", "/internal/charges",
                json={"order_ref": order_id, "amount_cents": total, "currency": shopping["currency"], "method": payment["method"], "card": payment.get("card"), "wallet": payment.get("wallet")},
                headers={"Idempotency-Key": key},
                route="/internal/charges",
            )
        except DependencyError as exc:
            await release_stock(reservation_id, order_id)
            timed_out = isinstance(exc, DependencyTimeoutError) or exc.status == 504
            ctx.log.error(f"Payment failed for order {order_id}", logger="orders.checkout", exc=exc, order_id=order_id)
            raise CheckoutError(504 if timed_out else 502, "payment_error", "payment could not be processed", outcome="payment_error") from exc
        if paid.status_code == 402:
            await release_stock(reservation_id, order_id)
            raise CheckoutError(402, "payment_declined", "payment was declined", outcome="payment_declined")
        if paid.status_code >= 400:
            await release_stock(reservation_id, order_id)
            raise CheckoutError(400, "invalid_payment", paid.json().get("message", "invalid payment"), outcome="error")
        charge_id = paid.json()["charge_id"]

        # 3. write the order, compensating if the write fails after the charge
        created = int(time.time())

        def write(c):
            ctx.faults.check("orders.create_order")
            c.execute(
                "INSERT INTO orders (id, user_id, status, subtotal_cents, tax_cents, shipping_cents, total_cents, currency, payment_method,"
                " charge_id, reservation_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (order_id, user_id, "CONFIRMED", shopping["subtotal_cents"], shopping["tax_cents"], shipping_cents, total, shopping["currency"],
                 payment["method"], charge_id, reservation_id, created, created),
            )
            c.executemany(
                "INSERT INTO order_items (order_id, product_id, name, unit_price_cents, qty) VALUES (?,?,?,?,?)",
                [(order_id, i["product_id"], i["name"], i["unit_price_cents"], i["qty"]) for i in shopping["items"]],
            )
            c.execute(
                "INSERT INTO outbox (id, order_id, user_id, topic, payload, status, next_attempt_at, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (new_id("obx", 10), order_id, user_id, "order_confirmation", json.dumps({"order_id": order_id, "total_cents": total}), "PENDING", created, created),
            )

        try:
            async with db.connection() as conn:
                await conn.run_tx(write)
        except Exception as exc:
            ctx.log.error(f"Order write failed after charge for order {order_id}, compensating", logger="orders.checkout", exc=exc, order_id=order_id)
            await refund_charge(charge_id, order_id)
            await release_stock(reservation_id, order_id)
            raise CheckoutError(500, "order_write_failed", "order could not be saved, payment refunded", outcome="error") from exc

        # 4. commit stock and clear the cart. Failures here never undo a paid order.
        try:
            await inventory.request("POST", f"/internal/reservations/{reservation_id}/commit", route="/internal/reservations/{id}/commit")
        except DependencyError as exc:
            ctx.log.error(f"Could not commit reservation for order {order_id}", logger="orders.checkout", exc=exc, order_id=order_id)
        try:
            await cart.request("POST", "/internal/cart/clear", headers={"X-User-Id": user_id}, route="/internal/cart/clear")
        except DependencyError:
            ctx.log.warn(f"Could not clear cart after order {order_id}", order_id=order_id)

        # 5. shipping. A failure leaves the order confirmed and queues a background retry.
        status = "FULFILMENT_PENDING"
        shipment = await book_shipment(order_id, shopping["item_count"])
        shipment_id = None
        if shipment:
            status, shipment_id = "SHIPPED", shipment["shipment_id"]
        else:
            ctx.log.warn(f"Shipping failed for order {order_id}, fulfilment pending", logger="orders.checkout", order_id=order_id)
        async with db.connection() as conn:
            await conn.execute("UPDATE orders SET status = ?, shipment_id = ?, updated_at = ? WHERE id = ?", (status, shipment_id, int(time.time()), order_id))

        ctx.log.info(f"Order {order_id} confirmed", logger="orders.checkout", order_id=order_id, total_cents=total)
        return order_view(
            {"id": order_id, "status": status, "subtotal_cents": shopping["subtotal_cents"], "tax_cents": shopping["tax_cents"],
             "shipping_cents": shipping_cents, "total_cents": total, "currency": shopping["currency"], "payment_method": payment["method"],
             "charge_id": charge_id, "shipment_id": shipment_id, "created_at": created},
            [{"product_id": i["product_id"], "name": i["name"], "unit_price_cents": i["unit_price_cents"], "qty": i["qty"]} for i in shopping["items"]],
        )

    # -- order history

    @app.get("/internal/orders")
    async def list_orders(limit: int = 20, x_user_id: str | None = Header(default=None)):
        if not x_user_id:
            raise ApiError(401, "unauthenticated", "missing user")
        async with db.connection() as conn:
            rows = await conn.fetchall(
                "SELECT * FROM orders WHERE user_id = ? ORDER BY created_at DESC LIMIT ?", (x_user_id, min(limit, 100))
            )
        return {"orders": [order_view(r, []) for r in rows]}

    @app.get("/internal/orders/{order_id}")
    async def get_order(order_id: str, x_user_id: str | None = Header(default=None)):
        if not x_user_id:
            raise ApiError(401, "unauthenticated", "missing user")
        async with db.connection() as conn:
            order = await conn.fetchone("SELECT * FROM orders WHERE id = ? AND user_id = ?", (order_id, x_user_id))
            if order is None:
                raise ApiError(404, "order_not_found", "order not found")
            items = await conn.fetchall(
                "SELECT product_id, name, unit_price_cents, qty FROM order_items WHERE order_id = ?", (order_id,)
            )
        return order_view(order, items)

    # -- background work

    async def fulfilment_retry_loop() -> None:
        while True:
            await asyncio.sleep(max(1.0, float(ctx.cfg("fulfilment_retry_interval_s")) / 3))
            try:
                cutoff = int(time.time() - float(ctx.cfg("fulfilment_retry_interval_s")))
                async with db.connection() as conn:
                    pending = await conn.fetchall(
                        "SELECT id, updated_at FROM orders WHERE status = 'FULFILMENT_PENDING' AND updated_at <= ? AND fulfilment_attempts < ? LIMIT 20",
                        (cutoff, int(ctx.cfg("fulfilment_max_attempts"))),
                    )
                for order in pending:
                    async with db.connection() as conn:
                        claimed = await conn.execute(
                            "UPDATE orders SET fulfilment_attempts = fulfilment_attempts + 1, updated_at = ? "
                            "WHERE id = ? AND status = 'FULFILMENT_PENDING' AND updated_at = ?",
                            (int(time.time()), order["id"], order["updated_at"]),
                        )
                    if not claimed:
                        continue
                    shipment = await book_shipment(order["id"], 1)
                    if shipment:
                        async with db.connection() as conn:
                            await conn.execute(
                                "UPDATE orders SET status = 'SHIPPED', shipment_id = ?, updated_at = ? WHERE id = ?",
                                (shipment["shipment_id"], int(time.time()), order["id"]),
                            )
                        ctx.log.info(f"Order {order['id']} shipped after retry", logger="orders.fulfilment", order_id=order["id"])
            except Exception as exc:  # noqa: BLE001
                ctx.log.error("Fulfilment retry failed", logger="orders.fulfilment", exc=exc)

    async def outbox_loop() -> None:
        """Delivers order notifications. A failing notifications-service never fails checkout."""
        while True:
            await asyncio.sleep(float(ctx.cfg("outbox_interval_s")))
            try:
                async with db.connection() as conn:
                    due = await conn.fetchall(
                        "SELECT id, order_id, user_id, topic, payload, attempts FROM outbox WHERE status = 'PENDING' AND next_attempt_at <= ? LIMIT 20",
                        (int(time.time()),),
                    )
                for row in due:
                    async with db.connection() as conn:
                        claimed = await conn.execute("UPDATE outbox SET status = 'SENDING' WHERE id = ? AND status = 'PENDING'", (row["id"],))
                    if not claimed:
                        continue
                    try:
                        await notifications.request(
                            "POST", "/internal/notifications",
                            json={"channel": "email", "template": row["topic"], "recipient_ref": user_ref(row["user_id"]), "data": json.loads(row["payload"])},
                            route="/internal/notifications",
                        )
                        status, attempts, delay = "SENT", row["attempts"] + 1, 0
                    except DependencyError:
                        attempts = row["attempts"] + 1
                        status, delay = "PENDING", min(60, 2**attempts)
                    async with db.connection() as conn:
                        await conn.execute(
                            "UPDATE outbox SET status = ?, attempts = ?, next_attempt_at = ? WHERE id = ?",
                            (status, attempts, int(time.time()) + delay, row["id"]),
                        )
            except Exception as exc:  # noqa: BLE001
                ctx.log.error("Outbox dispatch failed", logger="orders.outbox", exc=exc)

    return app
