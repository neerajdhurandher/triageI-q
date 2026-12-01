import asyncio
import socket

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from humio_log_mcp.app import create_app
from humio_log_mcp.ingest import MAX_BYTES

INGEST = "/api/v1/ingest/humio-structured"
QUERY = "/api/v1/repositories/shopsphere/query"


def auth(secret):
    return {"Authorization": "Bearer " + secret.get_secret_value()}


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8102") as c:
        yield c


def test_partial_ingest_and_beacon(client, settings, history):
    _, _, groups = history
    groups[0]["events"].append({"timestamp": 1, "attributes": {}})
    groups[1]["events"].append(groups[0]["events"][1])
    assert client.post(INGEST, headers=auth(settings.query_token), json=groups).status_code == 401
    report = client.post(INGEST, headers=auth(settings.ingest_token), json=groups).json()
    assert report == {"accepted": 5, "rejected": 1, "errors": [{"index": 3, "reason": "missing or invalid host"}]}
    body = {"queryString": "#service=payments-service level=ERROR | count()", "start": "5m", "end": "now"}
    assert client.post(QUERY, headers=auth(settings.ingest_token), json=body).status_code == 401
    response = client.post(QUERY, headers=auth(settings.query_token), json=body).json()
    assert response["columns"] == ["_count"] and response["rows"] == [{"_count": 2}]
    assert not response["truncated"] and response["scanned_events"] == 5
    live = client.post(QUERY, headers=auth(settings.query_token), json={**body, "isLive": True})
    assert live.status_code == 400 and live.json()["code"] == "UNSUPPORTED_QUERY"
    assert client.get("/health").json()["oldest_ts_ms"] == history[0]


def test_caps_and_mcp_origin(client, settings):
    headers = auth(settings.ingest_token)
    for data in (b" " * (MAX_BYTES + 1), b'[{"events":[' + b"{}," * 5000 + b'{}]}]'):
        assert client.post(INGEST, headers=headers, content=data).status_code == 413
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {"Accept": "application/json, text/event-stream"}
    assert client.post("/mcp", headers=headers, json=rpc).status_code == 401
    headers.update(auth(settings.mcp_token))
    assert client.post("/mcp", headers={**headers, "Origin": "https://untrusted.invalid"}, json=rpc).status_code == 403
    assert client.post("/mcp", headers=headers, json=rpc).status_code == 200


def test_streamable_http_sdk_session(settings, history):
    async def run():
        # An ephemeral loopback socket exercises the same transport as VS Code.
        config = settings.model_copy(update={"mcp_token": None})
        app = create_app(config)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(10):
                    while not server.started:
                        if task.done():
                            await task
                            pytest.fail("server stopped before startup")
                        await asyncio.sleep(.01)
                async with httpx.AsyncClient(base_url=url, trust_env=False) as http:
                    accepted = await http.post(INGEST, headers=auth(settings.ingest_token), json=history[2])
                    assert accepted.json()["accepted"] == 5
                async with asyncio.timeout(5), streamable_http_client(url + "/mcp") as (rx, tx):
                    async with ClientSession(rx, tx) as session:
                        await session.initialize()
                        tools = (await session.list_tools()).tools
                        assert [tool.name for tool in tools] == sorted("humio_" + n for n in (
                            "aggregate", "get_context", "get_event", "get_trace", "list_fields",
                            "list_repositories", "search_events", "timechart"))
                        assert all(tool.annotations.read_only_hint for tool in tools)
                        out = await session.call_tool("humio_search_events", {
                            "query": "level=ERROR", "start": "5m", "end": "now", "limit": 1})
                        assert not out.is_error and out.structured_content["truncated"]
                        assert out.structured_content["events"][0]["event_id"] == "err1"
                        missing = await session.call_tool("humio_get_event", {"event_id": "absent"})
                        assert missing.is_error and missing.structured_content["code"] == "NOT_FOUND"
                        doc = await session.read_resource("humio://event/err2")
                        assert '"connection refused"' in doc.contents[0].text
            finally:
                server.should_exit = True
                await task

    asyncio.run(run())
