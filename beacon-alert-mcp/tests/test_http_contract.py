import asyncio
import json
import socket
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from time import monotonic, sleep

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from mcp import Client
from pydantic import SecretStr

from beacon_alert_mcp.app import create_app
from beacon_alert_mcp.config import Settings


@pytest.fixture
def settings(tmp_path):
    path = tmp_path / "services.yaml"
    path.write_text("""services:
    - name: shipping-service
      instances: [{id: shipping-1, url: "http://shipping-1:8087"}]
""")
    return Settings(db=tmp_path / "alerts.db", catalog_path=path,
                    rules_dir=Path(__file__).resolve().parents[1] / "rules")


def fixture_transport(request):
    assert request.url.host == "shipping-1"
    if request.url.path == "/metrics":
        return httpx.Response(200, text='disk_usage_ratio{mount="/"} 0.91\n')
    return httpx.Response(503)


@contextmanager
def live(settings):
    app = create_app(settings, transport=httpx.MockTransport(fixture_transport))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.01)
            assert server.started
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive()


def test_rest_and_sdk_read_same_live_episode(settings):
    async def check(url):
        async with httpx.AsyncClient(base_url=url, trust_env=False) as rest, Client(url + "/mcp") as mcp:
            tools = (await mcp.list_tools()).tools
            assert [t.name for t in tools] == ["beacon_get_alert", "beacon_get_health_status", "beacon_get_rule",
                                               "beacon_list_alerts", "beacon_list_rules"]
            assert all(t.annotations.read_only_hint for t in tools)
            page = (await mcp.call_tool("beacon_list_alerts", {"severity": "warning"})).structured_content
            alert, = page["alerts"]
            detail = (await rest.get("/api/v1/alerts/" + alert["id"])).json()
            assert detail["transitions"][-1]["to_state"] == "firing"
            assert detail == (await mcp.call_tool("beacon_get_alert", {"alert_id": alert["id"]})).structured_content
            assert detail == json.loads((await mcp.read_resource("beacon://alert/" + alert["id"])).contents[0].text)
            rules = (await mcp.read_resource("beacon://rules")).contents[0].text
            assert len(json.loads(rules)["rules"]) == 3
            assert detail["rule_version"] == json.loads((await mcp.read_resource(
                "beacon://rule/shipping-disk-usage")).contents[0].text)["rule_version"]
            assert alert["id"] in (await rest.get("/alerts")).text
            assert detail["name"] in (await rest.get("/alerts/" + alert["id"])).text
            assert (await rest.get("/health")).json()["targets"][0]["status_code"] == 503
            assert "beacon_scrapes_up 1" in (await rest.get("/metrics")).text
            missing = await mcp.call_tool("beacon_get_alert", {"alert_id": "missing"})
            assert missing.is_error and "ALERT_NOT_FOUND" in missing.content[0].text
            assert (await rest.get("/api/v1/alerts/missing")).status_code == 404
            assert (await rest.get("/api/v1/alerts?limit=101")).json()["detail"].startswith("LIMIT_EXCEEDED")
            assert (await rest.get("/api/v1/alerts?since=2026-02-01&until=2026-01-01")).json()["detail"].startswith(
                "INVALID_TIME_RANGE")

    with live(settings) as url:
        asyncio.run(check(url))


def test_origin_and_optional_mcp_bearer(settings):
    settings.mcp_token = SecretStr("local-test-only")
    with TestClient(create_app(settings, transport=httpx.MockTransport(fixture_transport)),
                    base_url="http://127.0.0.1") as rest:
        assert rest.post("/mcp").status_code == 401
        auth = {"Authorization": "Bearer local-test-only"}
        assert rest.post("/mcp", headers={**auth, "Origin": "https://untrusted.invalid"}).status_code == 403
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2026-07-28", "capabilities": {},
                           "clientInfo": {"name": "contract-test", "version": "1"}}}
        headers = {**auth, "Accept": "application/json, text/event-stream"}
        assert rest.post("/mcp", headers={**headers, "Host": "untrusted.invalid"}, json=init).status_code == 421
        assert rest.post("/mcp", headers=headers, json=init).status_code == 200
        assert rest.get("/api/v1/rules").status_code == 200
