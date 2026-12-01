from __future__ import annotations

import random
import time

from fastapi import Header
from fastapi.responses import JSONResponse

from shopsphere_common.app import create_service_app
from shopsphere_common.clients import CircuitBreaker, CircuitOpenError, DependencyError, DependencyTimeoutError
from shopsphere_common.errors import ApiError
from shopsphere_common.ids import new_id
from shopsphere_common.settings import Settings

from .tokenizer import tokenize_card

SCHEMA = """
CREATE TABLE IF NOT EXISTS charges (
  id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE NOT NULL, order_ref TEXT, amount_cents INTEGER NOT NULL,
  currency TEXT NOT NULL, method TEXT NOT NULL, status TEXT NOT NULL, token TEXT, psp_ref TEXT,
  decline_reason TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS refunds (
  id TEXT PRIMARY KEY, charge_id TEXT UNIQUE NOT NULL, amount_cents INTEGER NOT NULL, status TEXT NOT NULL,
  psp_refund_ref TEXT, reason TEXT, created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency_keys (
  key TEXT PRIMARY KEY, charge_id TEXT NOT NULL, created_at INTEGER NOT NULL
);
"""

WALLETS = {"applepay", "googlepay", "paypal"}


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env("payments-service")
    app = create_service_app(
        settings,
        config_defaults={
            "psp_timeout_ms": 2500,
            "psp_breaker_failure_ratio": 0.5,
            "psp_breaker_window_s": 30,
            "psp_breaker_min_calls": 10,
            "psp_breaker_open_s": 10,
        },
    )
    ctx = app.state.ctx
    db = ctx.add_db("payments", pool_size=20)
    charges_total = ctx.metrics.counter("payment_charges_total", "Charge outcomes", ["outcome", "method"])
    breaker = CircuitBreaker(
        lambda: {
            "failure_ratio": float(ctx.cfg("psp_breaker_failure_ratio")),
            "window_s": float(ctx.cfg("psp_breaker_window_s")),
            "min_calls": int(ctx.cfg("psp_breaker_min_calls")),
            "open_s": float(ctx.cfg("psp_breaker_open_s")),
        }
    )
    psp = ctx.client("external-psp", timeout_key="psp_timeout_ms", default_timeout_ms=2500, default_retries=0, breaker=breaker)
    ctx.require("external-psp")
    fake_rng = random.Random(settings.sim_seed)

    @ctx.on_startup
    async def init() -> None:
        await db.init_schema(SCHEMA)

    def validate(body: dict) -> tuple[str, str]:
        method = body.get("method")
        if method == "card":
            card = body.get("card") or {}
            if not all(k in card for k in ("brand", "last4", "exp_month", "exp_year")) or len(str(card["last4"])) != 4:
                raise ApiError(400, "invalid_card", "card brand, last4, exp_month and exp_year are required")
        elif method == "wallet":
            if (body.get("wallet") or {}).get("provider") not in WALLETS:
                raise ApiError(400, "invalid_wallet", "wallet.provider must be one of " + ", ".join(sorted(WALLETS)))
        else:
            raise ApiError(400, "invalid_method", "method must be card or wallet")
        amount = int(body.get("amount_cents", 0))
        if amount <= 0:
            raise ApiError(400, "invalid_amount", "amount_cents must be positive")
        return method, str(body.get("currency", "USD"))

    def result(charge: dict, replayed: bool = False) -> dict:
        return {"charge_id": charge["id"], "status": charge["status"], "psp_ref": charge["psp_ref"], "replayed": replayed}

    @app.post("/internal/charges", status_code=201)
    async def create_charge(body: dict, idempotency_key: str | None = Header(default=None)):
        key = idempotency_key or body.get("idempotency_key")
        if not key:
            raise ApiError(400, "missing_idempotency_key", "Idempotency-Key is required")
        method, currency = validate(body)
        order_ref = body.get("order_ref")

        async with db.connection() as conn:
            existing = await conn.fetchone("SELECT * FROM charges WHERE idempotency_key = ?", (key,))
            if existing and existing["status"] in ("APPROVED", "REFUNDED"):
                charges_total.labels(outcome="replayed", method=method).inc()
                return JSONResponse(result(existing, True), status_code=200)
            if existing and existing["status"] == "DECLINED":
                charges_total.labels(outcome="replayed", method=method).inc()
                raise ApiError(402, "payment_declined", "payment declined", charge_id=existing["id"], reason=existing["decline_reason"])
            now = int(time.time())
            charge_id = existing["id"] if existing else new_id("chg", 10)
            if not existing:
                def create(c):
                    c.execute(
                        "INSERT INTO charges (id, idempotency_key, order_ref, amount_cents, currency, method, status, created_at, updated_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?)",
                        (charge_id, key, order_ref, int(body["amount_cents"]), currency, method, "PENDING", now, now),
                    )
                    c.execute("INSERT OR IGNORE INTO idempotency_keys (key, charge_id, created_at) VALUES (?,?,?)", (key, charge_id, now))

                await conn.run_tx(create)

        async def finish(status: str, **fields) -> None:
            sets = ", ".join(f"{k} = ?" for k in fields)
            async with db.connection() as conn:
                await conn.execute(
                    f"UPDATE charges SET status = ?, updated_at = ?{', ' + sets if sets else ''} WHERE id = ?",
                    (status, int(time.time()), *fields.values(), charge_id),
                )

        token = None
        if method == "card":
            try:
                token = tokenize_card(ctx.faults, body["card"])
            except Exception as exc:
                charges_total.labels(outcome="error", method=method).inc()
                ctx.log.error(f"Card tokenization failed for order {order_ref}", logger="payments.tokenizer", exc=exc, order_id=order_ref)
                await finish("ERROR")
                raise ApiError(500, "tokenization_failed", "card tokenization failed") from exc
        else:
            token = "tok_test_wallet_" + str(body["wallet"]["provider"])

        if settings.emit_fake_secrets and fake_rng.random() < 0.02:
            ctx.log.info("PSP request signed", logger="payments.psp", psp_auth="Bearer FAKE_SECRET_sk_test_00000000deadbeef")

        try:
            resp = await psp.request(
                "POST", "/charges", json={"amount_cents": body["amount_cents"], "currency": currency, "token": token, "idempotency_key": key},
                route="/psp/charges",
            )
        except DependencyTimeoutError as exc:
            charges_total.labels(outcome="error", method=method).inc()
            ctx.log.error(f"PSP timed out for order {order_ref}", logger="payments.psp", exc=exc, order_id=order_ref)
            await finish("ERROR", token=token)
            raise ApiError(504, "psp_timeout", "payment provider timed out") from exc
        except CircuitOpenError as exc:
            charges_total.labels(outcome="error", method=method).inc()
            await finish("ERROR", token=token)
            raise ApiError(503, "psp_unavailable", "payment provider unavailable") from exc
        except DependencyError as exc:
            charges_total.labels(outcome="error", method=method).inc()
            ctx.log.error(f"PSP call failed for order {order_ref}", logger="payments.psp", exc=exc, order_id=order_ref)
            await finish("ERROR", token=token)
            raise ApiError(502, "psp_error", "payment provider error") from exc

        data = resp.json()
        if resp.status_code == 402:
            await finish("DECLINED", token=token, decline_reason=data.get("reason"))
            charges_total.labels(outcome="declined", method=method).inc()
            ctx.log.info(f"Payment declined for order {order_ref}", logger="payments.charges", order_id=order_ref)
            raise ApiError(402, "payment_declined", "payment declined", charge_id=charge_id, reason=data.get("reason"))
        await finish("APPROVED", token=token, psp_ref=data["psp_ref"])
        charges_total.labels(outcome="approved", method=method).inc()
        ctx.log.info(f"Charge approved for order {order_ref}", logger="payments.charges", order_id=order_ref)
        return {"charge_id": charge_id, "status": "APPROVED", "psp_ref": data["psp_ref"], "replayed": False}

    @app.post("/internal/refunds", status_code=201)
    async def refund(body: dict):
        charge_id = body.get("charge_id")
        async with db.connection() as conn:
            charge = await conn.fetchone("SELECT * FROM charges WHERE id = ?", (charge_id,))
            if charge is None:
                raise ApiError(404, "charge_not_found", "charge not found")
            done = await conn.fetchone("SELECT * FROM refunds WHERE charge_id = ?", (charge_id,))
        if done:
            return JSONResponse({"refund_id": done["id"], "status": done["status"], "replayed": True}, status_code=200)
        if charge["status"] != "APPROVED":
            raise ApiError(409, "charge_not_refundable", "only approved charges can be refunded")
        amount = int(body.get("amount_cents") or charge["amount_cents"])
        resp = await psp.request("POST", "/refunds", json={"psp_ref": charge["psp_ref"], "amount_cents": amount}, route="/psp/refunds")
        refund_id = new_id("rfd", 10)
        async with db.connection() as conn:
            await conn.run_tx(
                lambda c: (
                    c.execute(
                        "INSERT INTO refunds (id, charge_id, amount_cents, status, psp_refund_ref, reason, created_at) VALUES (?,?,?,?,?,?,?)",
                        (refund_id, charge_id, amount, "REFUNDED", resp.json().get("refund_ref"), body.get("reason"), int(time.time())),
                    ),
                    c.execute("UPDATE charges SET status = 'REFUNDED', updated_at = ? WHERE id = ?", (int(time.time()), charge_id)),
                )
            )
        ctx.log.info(f"Charge refunded for order {charge['order_ref']}", logger="payments.refunds", order_id=charge["order_ref"])
        return {"refund_id": refund_id, "status": "REFUNDED", "replayed": False}

    return app
