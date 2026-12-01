import argparse
import secrets
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import Settings
from .domain import JiraError
from .mcp_server import build_server
from .rest import routes
from .store.repository import Store

BODY_LIMIT = 256 * 1024


def error(status: int, message: str, fields: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"errorMessages": [message], "errors": fields or {}}, status_code=status)


class LocalAccess:
    def __init__(self, app: ASGIApp, settings: Settings):
        self.app, self.settings = app, settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        if any(origin not in self.settings.origins for origin in headers.getlist("origin")):
            await error(403, "ORIGIN_DENIED: untrusted origin")(scope, receive, send)
            return
        path = scope["path"]
        mcp = path.rstrip("/") == "/mcp"
        rest_write = path.startswith("/rest/") and scope["method"] not in ("GET", "HEAD", "OPTIONS")
        if rest_write or (mcp and self.settings.mcp_token):
            token = self.settings.api_token if rest_write else self.settings.mcp_token
            auth = headers.get("authorization", "")
            if not token or not secrets.compare_digest(
                auth.encode(), ("Bearer " + token.get_secret_value()).encode()
            ):
                await error(401, "UNAUTHORIZED: valid bearer token required")(scope, receive, send)
                return
        if rest_write:
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                chunk = message.get("body", b"")
                if len(body) + len(chunk) > BODY_LIMIT:
                    await error(413, "LIMIT_EXCEEDED: request body too large")(scope, receive, send)
                    return
                body.extend(chunk)
                if not message.get("more_body"):
                    break

            delivered = False

            async def buffered() -> Message:
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": bytes(body), "more_body": False}
                return await receive()

            await self.app(scope, buffered, send)
        else:
            await self.app(scope, receive, send)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    store = Store(settings.db, settings.base_url)
    mcp = build_server(store, settings)
    transport = TransportSecuritySettings(allowed_hosts=settings.allowed_hosts, allowed_origins=list(settings.origins))
    http = mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True,
                                   max_request_body_size=BODY_LIMIT, transport_security=transport)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        store.initialize()
        async with mcp.session_manager.run():
            yield

    app = FastAPI(title="Jira Local MCP", lifespan=lifespan)
    app.add_middleware(LocalAccess, settings=settings)

    @app.exception_handler(JiraError)
    async def jira_error(_: Request, exc: JiraError):
        return error(exc.status, str(exc), {exc.field: str(exc)} if exc.field else None)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError):
        fields = {".".join(map(str, e["loc"])): e["msg"] for e in exc.errors()}
        return error(400, "INVALID_FIELD: invalid request", fields)

    app.include_router(routes(store))
    app.mount("/", http)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve synthetic local Jira tickets.")
    parser.add_argument("--stdio", action="store_true", help="serve only MCP over stdio")
    args = parser.parse_args()
    settings = Settings.from_env()
    if args.stdio:
        store = Store(settings.db, settings.base_url)
        store.initialize()
        build_server(store, settings).run(transport="stdio")
    else:
        uvicorn.run(create_app(settings), host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
