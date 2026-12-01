import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from datetime import datetime
from html import escape
from urllib.parse import quote

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from mcp.server.transport_security import TransportSecuritySettings

from .config import Settings, load_targets, seconds
from .mcp_server import build_server
from .monitor import Monitor
from .rules import RulePack, Severity
from .store import Status, Store


def create_app(settings: Settings | None = None, *, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    store = Store(settings.db)
    pack = RulePack.load(settings.rules_dir / f"{settings.rule_pack}.yaml")
    monitor = Monitor(load_targets(settings.catalog_path), pack, store)
    mcp = build_server(monitor)
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]", "[::1]:*"],
        allowed_origins=list(settings.allowed_origins),
    )
    http = mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True,
                                   max_request_body_size=256 * 1024, transport_security=security)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        store.initialize()
        async with (httpx.AsyncClient(transport=transport, follow_redirects=False, trust_env=False) as client,
                    mcp.session_manager.run(), asyncio.TaskGroup() as tasks):
            task = tasks.create_task(monitor.run(client, seconds(settings.scrape_interval)))
            try:
                yield
            finally:
                task.cancel()

    app = FastAPI(title="Beacon Alert MCP", lifespan=lifespan)

    @app.middleware("http")
    async def local_access(request: Request, call_next):
        if any(origin not in settings.allowed_origins for origin in request.headers.getlist("origin")):
            return JSONResponse({"detail": "ORIGIN_DENIED"}, status_code=403)
        token = settings.mcp_token
        if request.url.path.rstrip("/") == "/mcp" and token is not None:
            if not token.get_secret_value() or not secrets.compare_digest(
                request.headers.get("authorization", "").encode(), ("Bearer " + token.get_secret_value()).encode()
            ):
                return JSONResponse({"detail": "UNAUTHORIZED"}, status_code=401)
        return await call_next(request)

    @app.get("/health")
    async def health():
        return monitor.health()

    @app.get("/metrics", response_class=PlainTextResponse)
    async def metrics():
        rows = monitor.results
        return (f"# TYPE beacon_targets gauge\nbeacon_targets {len(rows)}\n"
                f"# TYPE beacon_scrapes_up gauge\nbeacon_scrapes_up {sum(r['up'] == 1 for r in rows)}\n"
                f"# TYPE beacon_targets_ready gauge\nbeacon_targets_ready {sum(r['ok'] is True for r in rows)}\n")

    @app.get("/api/v1/rules")
    async def list_rules(service: str | None = None):
        return pack.listing(service)

    @app.get("/api/v1/alerts")
    def list_alerts(status: Status | None = None, service: str | None = None, severity: Severity | None = None,
                    rule_id: str | None = None, since: datetime | None = None, until: datetime | None = None,
                    limit: int = 100, cursor: str | None = None):
        try:
            return store.alerts(status, service, severity, rule_id, since, until, limit, cursor)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/v1/alerts/{alert_id}")
    def detail(alert_id: str):
        try:
            return store.detail(alert_id)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/alerts", response_class=HTMLResponse)
    def alert_page():
        items = []
        for row in store.alerts()["alerts"]:
            items.append(f'<li><a href="/alerts/{quote(row["id"])}">{escape(row["name"])}</a>'
                         f' - {escape(row["labels"]["instance"])} - {escape(row["status"])}</li>')
        return ("<!doctype html><title>Beacon alerts</title><h1>Beacon alerts</h1>"
                + ("<ul>" + "".join(items) + "</ul>" if items else "<p>No alert episodes yet.</p>"))

    @app.get("/alerts/{alert_id}", response_class=HTMLResponse)
    def detail_page(alert_id: str):
        return ('<!doctype html><title>Beacon episode</title><a href="/alerts">All alerts</a><pre>'
                + escape(json.dumps(detail(alert_id), indent=2)) + "</pre>")

    app.mount("/", http)
    return app


def main() -> None:
    settings = Settings.from_env()
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
