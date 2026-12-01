import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from mcp import Client
from mcp.server import MCPServer
from pydantic import JsonValue

from triageiq import evidence
from triageiq.config import load_config
from triageiq.demo import Demo
from triageiq.events import normalize
from triageiq.jira import import_pages
from triageiq.mcp_client import SourceError
from triageiq.store import Store


def test_jira_keyset_paging_and_overlap(tmp_path):
    store = Store(tmp_path / "live.db", *load_config())
    store.set_mode("jira")
    issues = Demo.model_validate_json(Path("fixtures/demo.json").read_bytes()).issues[:2]
    issues[1].fields.updated = issues[0].fields.updated
    calls = []
    server = MCPServer("test-jira")

    @server.tool(structured_output=True)
    def jira_search_issues(jql: str, max_results: int, fields: list[str]) -> dict[str, JsonValue]:
        calls.append(jql)
        assert "ORDER BY updated ASC, key ASC" in jql
        assert "customfield_10102" not in fields
        remaining = issues[1:] if 'key > "INC-1423"' in jql else issues
        return {"total": len(remaining), "issues": [i.model_dump(mode="json") for i in remaining[:max_results]]}

    async def run():
        async with Client(server) as client:
            first = await import_pages(client, store, 1)
            store.sync_status("ok", first.watermark)
            second = await import_pages(client, store, 1)
            assert (first.read, first.inserted, second.read, second.inserted) == (2, 2, 2, 0)
    asyncio.run(run())
    assert "updated >=" in calls[2]


def test_partial_evidence_keeps_other_collector_and_redacts(monkeypatch, tmp_path):
    logs = MCPServer("test-humio")

    @logs.tool(structured_output=True)
    def humio_aggregate(query: str, start: str, end: str) -> dict[str, JsonValue]:
        assert "#service=payments-service level=ERROR" in query
        assert start < "2026-12-01T07:42:00Z" < end
        return {"rows": [{"error.type": "TimeoutError", "error.location": "ops@example.org", "_count": 4,
                          "min(@timestamp)": 1796110920000}], "truncated": False}

    @asynccontextmanager
    async def connect(source):
        if source == "beacon":
            raise SourceError("beacon unavailable")
        async with Client(logs) as client:
            yield client
    monkeypatch.setattr(evidence, "connect", connect)
    window = asyncio.run(evidence.collect_window("payments-service", datetime(2026, 12, 1, 7, 42, tzinfo=UTC), 60))
    assert window["humio"]["items"][0]["text"] == "TimeoutError at [REDACTED]: 4 errors"
    assert window["beacon"] == {"status": "failed", "error": "beacon unavailable", "items": []}
    store = Store(tmp_path / "live.db", *load_config())
    store.set_mode("jira")
    issue = Demo.model_validate_json(Path("fixtures/demo.json").read_bytes()).issues[0]
    store.ingest(normalize(issue, store.catalog))
    cid = store.clusters()[0]["id"]
    store.save_evidence(window, cid)
    report = store.detail(cid)["rca"]
    assert report["collector_status"]["beacon"] == "failed"
    assert report["live_evidence"]["humio"]["items"] and report["hypotheses"] == []
