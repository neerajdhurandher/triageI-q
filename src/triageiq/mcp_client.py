import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

Source = Literal["jira", "humio", "beacon"]
PORTS = {"jira": 8101, "humio": 8102, "beacon": 8103}


class SourceError(RuntimeError):
    pass


@asynccontextmanager
async def connect(source: Source) -> AsyncIterator[Client]:
    prefix = source.upper()
    url = os.environ.get(prefix + "_MCP_URL", f"http://127.0.0.1:{PORTS[source]}/mcp")
    token = os.environ.get(prefix + "_MCP_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with httpx2.AsyncClient(headers=headers, timeout=10, trust_env=False) as http:
            async with Client(streamable_http_client(url, http_client=http), read_timeout_seconds=10) as client:
                yield client
    except (httpx2.HTTPError, MCPError, OSError, ExceptionGroup) as exc:
        raise SourceError(f"{source} MCP request failed ({type(exc).__name__}); check endpoint, token and server") from None
