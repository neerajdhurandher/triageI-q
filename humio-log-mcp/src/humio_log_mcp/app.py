import asyncio
import json
import secrets
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import Settings
from .domain import LogError
from .ingest import MAX_BYTES
from .mcp_server import build_server
from .store import Store, Time


class QueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    queryString: str = Field(max_length=4096)
    start: Time
    end: Time
    isLive: bool = False


class BearerGate:
    def __init__(self, app: ASGIApp, settings: Settings):
        self.app, self.settings = app, settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "http":
            path = scope["path"]
            token: SecretStr | None = None
            if path.startswith("/api/v1/ingest/"):
                token = self.settings.ingest_token
            elif path.startswith("/api/v1/repositories/"):
                token = self.settings.query_token
            elif path.rstrip("/") == "/mcp":
                token = self.settings.mcp_token
            if token is not None:
                header = Headers(scope=scope).get("authorization", "")
                scheme, _, value = header.partition(" ")
                if scheme.lower() != "bearer" or not secrets.compare_digest(
                    value.encode(), token.get_secret_value().encode()
                ):
                    await JSONResponse({"detail": "invalid bearer token"}, status_code=401,
                                       headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                    return
        await self.app(scope, receive, send)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    store = Store(settings)
    server = build_server(store)
    transport = server.streamable_http_app(
        stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]", "[::1]:*"],
            allowed_origins=[o.strip() for o in settings.allowed_origins.split(",") if o.strip()],
        ),
    )

    async def retain():
        while True:
            deleted = await run_in_threadpool(store.expire)
            await asyncio.sleep(0 if deleted == 1000 else 60)

    @asynccontextmanager
    async def lifespan(app):
        await run_in_threadpool(store.initialize)
        async with transport.router.lifespan_context(transport), asyncio.TaskGroup() as tasks:
            worker = tasks.create_task(retain())
            try:
                yield
            finally:
                worker.cancel()

    app = FastAPI(title="humio-log-mcp", lifespan=lifespan)
    app.add_middleware(BearerGate, settings=settings)

    @app.exception_handler(LogError)
    async def error(request: Request, exc: LogError):
        return JSONResponse({"code": exc.code, "message": exc.message}, status_code=exc.status)

    @app.get("/health")
    def health():
        return store.health()

    @app.post("/api/v1/ingest/humio-structured")
    async def ingest(request: Request):
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BYTES:
                raise LogError("LIMIT_EXCEEDED", "maximum 5 MiB per ingest request", 413)
            body.extend(chunk)
        try:
            groups = json.loads(body)
        except (ValueError, RecursionError) as exc:
            raise LogError("INVALID_BATCH", "expected a JSON array") from exc
        return await run_in_threadpool(store.ingest, groups)

    @app.post("/api/v1/repositories/{repo}/query")
    def query(repo: str, body: QueryRequest):
        if body.isLive:
            raise LogError("UNSUPPORTED_QUERY", "live queries are not supported")
        return store.query(body.queryString, body.start, body.end, repo)

    app.mount("/", transport)
    return app


def main():
    settings = Settings()
    uvicorn.run(create_app(settings), host=settings.local_host, port=settings.local_port)
