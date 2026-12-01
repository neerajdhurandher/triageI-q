import asyncio
import socket
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import Thread
from time import monotonic, sleep

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from mcp import Client
from pydantic import SecretStr

from jira_local_mcp.app import BODY_LIMIT, create_app
from jira_local_mcp.config import Settings
from jira_local_mcp.domain import IssueInput
from jira_local_mcp.jql import compile_jql
from jira_local_mcp.mcp_server import build_server
from jira_local_mcp.store.repository import Store


AUTH = {"Authorization": "Bearer synthetic-test-only"}
CREATE = {"fields": {
    "project": {"key": "INC"}, "issuetype": {"name": "Incident"},
    "summary": "Checkout <offline>", "description": "Connection refused by tokenizer",
    "priority": {"name": "Critical"}, "components": [{"name": "payments-service"}],
    "labels": ["auto", "prod"], "customfield_10101": {"value": "BAD_DEPLOY"}, "customfield_10107": 4,
}}
API = "/rest/api/2"


@pytest.fixture
def settings(tmp_path):
    return Settings(db=tmp_path / "jira.db", api_token=SecretStr("synthetic-test-only"))


@pytest.fixture
def rest(settings):
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8101", headers=AUTH) as client:
        yield client


def test_rest_workflow_and_polling(rest, settings):
    headers = {"Idempotency-Key": "beacon-firing"}
    response = rest.post(f"{API}/issue", headers=headers, json=CREATE)
    assert response.status_code == 201
    issue = response.json()
    key = issue["key"]
    assert key == "INC-1"
    assert rest.get(issue["self"]).json() == issue
    assert issue["fields"]["resolution"] is None
    assert "&lt;offline&gt;" in rest.get(f"/browse/{key}").text

    url = f"{API}/issue/{key}/transitions"
    assert [t["name"] for t in rest.get(url).json()["transitions"]] == ["In Progress", "Resolved"]
    assert rest.post(url, json={"transition": {"name": "Closed"}}).json()["errorMessages"][0].startswith("INVALID_TRANSITION")
    assert rest.post(url, json={"transition": {"name": "Resolved"}}).status_code == 400
    resolved = rest.post(url, json={"transition": {"name": "Resolved"}, "resolution": {"name": "Fixed"},
                                    "comment": "Rolled back checkout."}).json()
    assert resolved["fields"]["resolutiondate"] and resolved["fields"]["comment"]["total"] == 1
    assert rest.post(f"{API}/issue", headers=headers, json=CREATE).json() == issue

    queries = [
        "project in (INC, SUP) AND updated >= -5m ORDER BY updated ASC",
        'project = INC AND issuetype = Incident AND statusCategory = done AND '
        '"Root Cause Category" IS NOT EMPTY AND resolved >= -90d ORDER BY resolved DESC',
        'text ~ "connection refused" AND (NOT priority = Minor OR labels IN (other))',
        'cf[10107] >= 4 AND labels NOT IN (other) AND summary ~ "checkout"',
    ]
    for query in queries:
        page = rest.get(f"{API}/search", params={"jql": query, "fields": "summary", "expand": "changelog"}).json()
        assert page["total"] == 1 and page["issues"][0]["fields"] == {"summary": "Checkout <offline>"}
        assert len(page["issues"][0]["changelog"]["histories"]) == 3
    assert rest.get(f"{API}/search", params={"startAt": 1}).json()["issues"] == []
    assert rest.get(f"{API}/search", params={"maxResults": 101}).status_code == 400
    reopened = rest.post(url, json={"transition": {"name": "Reopened"}}).json()
    assert reopened["fields"]["resolutiondate"] is None and reopened["fields"]["resolution"] is None

    with TestClient(create_app(settings)) as restarted:
        assert restarted.get(f"{API}/issue/{key}", params={"expand": "changelog"}).json() == reopened


def test_search_onset_window_and_sort(settings):
    store = Store(settings.db, settings.base_url)
    store.initialize()
    for i, (service, ts) in enumerate((
        ("payments-service", "06:39"), ("payments-service", "06:40"),
        ("orders-service", "07:00"), ("payments-service", "08:00"), ("payments-service", "08:01")
    ), 1):
        issue = store.create(IssueInput(project="INC", issue_type="Incident", summary=str(i), components=[service]),
                             "scenario-bot")
        with store.transaction(write=True) as db:
            db.execute("UPDATE issues SET created=? WHERE key=?", (f"2026-12-01T{ts}:00.000+0000", issue.key))
    query = ('component = "payments-service" AND created >= "2026-12-01 06:40" '
             'AND created <= "2026-12-01 08:00" ORDER BY created DESC, key ASC')
    page = store.search(query, 0, 1, ["summary"], False)
    assert (page.total, [i.key for i in page.issues]) == (2, ["INC-4"])
    assert store.search(query, 1, 1, [], False).issues[0].key == "INC-2"


def test_rest_edit_reindexes_records_history_and_rolls_back_invalid_changes(rest):
    issue = rest.post(f"{API}/issue", json=CREATE).json()
    url = f"{API}/issue/{issue['key']}"
    patch = {"summary": "Latency spike", "assignee": {"name": "oncall-payments-1"},
             "customfield_10102": "Slow query", "labels": ["triage"]}
    updated = rest.put(url, json={"fields": patch}).json()
    assert updated["fields"]["assignee"]["name"] == "oncall-payments-1"
    assert updated["fields"]["labels"] == ["triage"]
    assert rest.get(f"{API}/search", params={"jql": 'summary ~ "latency"'}).json()["total"] == 1
    assert rest.get(f"{API}/search", params={"jql": 'summary ~ "checkout"'}).json()["total"] == 0
    assert rest.put(url, json={"fields": {"summary": "Must roll back", "priority": {"name": "Invalid"}}}).status_code == 400
    assert rest.put(url, json={"fields": {"status": "Closed"}}).status_code == 400
    final = rest.get(url, params={"expand": "changelog"}).json()
    assert final["fields"] == updated["fields"]
    changes = final["changelog"]["histories"][-1]["items"]
    assert {i["field"] for i in changes} == set(patch)


def test_jql_dates_and_errors(rest):
    _, dates, _ = compile_jql("updated >= startOfWeek() AND created < now()",
                              datetime(2026, 12, 1, 7, 42, tzinfo=UTC))
    assert dates == ["2026-11-30T00:00:00.000+0000", "2026-12-01T07:42:00.000+0000"]
    for query, code in [('project IN (INC,)', 'INVALID_JQL: at'), ('sprint = 2', 'UNSUPPORTED_JQL'),
                        ('updated >= -9999999999999w', 'INVALID_JQL'), ('project = INC; SELECT', 'INVALID_JQL')]:
        r = rest.get(f"{API}/search", params={"jql": query})
        assert r.status_code == 400 and r.json()["errorMessages"][0].startswith(code)
    assert rest.get(f"{API}/search", params={"jql": '''summary = "x' OR 1=1"'''}).json()["total"] == 0


def test_security_and_validation(settings):
    with TestClient(create_app(settings.model_copy(update={"mcp_token": SecretStr("mcp-test")}))) as c:
        assert c.post(f"{API}/issue", json=CREATE).status_code == 401
        assert c.post("/mcp", headers=AUTH).status_code == 401
        assert c.get("/health", headers={"Origin": "https://untrusted.invalid"}).status_code == 403
        assert c.post(f"{API}/issue", headers=AUTH, content=b"x" * (BODY_LIMIT + 1)).status_code == 413
        bad = {"fields": {**CREATE["fields"], "customfield_10101": "NotACategory"}}
        assert c.post(f"{API}/issue", headers=AUTH, json=bad).json()["errors"].keys() == {"customfield_10101"}
        assert c.post(f"{API}/issue", headers=AUTH, json={"fields": {}}).status_code == 400
        assert c.get(f"{API}/search").json()["total"] == 0
    with TestClient(create_app(settings.model_copy(update={"api_token": None}))) as c:
        assert c.post(f"{API}/issue", headers=AUTH, json=CREATE).status_code == 401


def test_mcp_write_contract(settings):
    store = Store(settings.db, settings.base_url)
    store.initialize()

    async def run():
        server = build_server(store, settings.model_copy(update={"allow_writes": True}))
        async with Client(server) as client:
            args = {"project": "INC", "issue_type": "Incident", "summary": "Synthetic", "idempotency_key": "one"}
            a = (await client.call_tool("jira_create_issue", args)).structured_content
            assert (await client.call_tool("jira_create_issue", args)).structured_content == a
            b = (await client.call_tool("jira_create_issue", {**args, "idempotency_key": "two"})).structured_content
            key = a["key"]
            comment = {"key": key, "body": "Investigating", "idempotency_key": "note"}
            for _ in range(2):
                assert not (await client.call_tool("jira_add_comment", comment)).is_error
                assert not (await client.call_tool("jira_add_labels", {"key": key, "labels": ["prod"]})).is_error
            await client.call_tool("jira_link_issues", {"from_key": key, "to_key": b["key"], "link_type": "Causes"})
            links = (await client.call_tool("jira_get_linked_issues", {"key": b["key"]})).structured_content
            assert links["links"] == [{"direction": "inward", "issue": {"key": key}, "type": "Causes"}]
            updated = (await client.call_tool("jira_transition_issue", {"key": key, "to_status": "In Progress"}))
            assert updated.structured_content["fields"]["status"]["name"] == "In Progress"
            assert (await client.call_tool("jira_get_comments", {"key": key})).structured_content["total"] == 1
            history = (await client.call_tool("jira_get_changelog", {"key": key})).structured_content["histories"]
            assert [i["items"][0]["field"] for i in history] == ["status", "comment", "labels", "issuelinks", "status"]
            missing = await client.call_tool("jira_get_issue", {"key": "INC-9999"})
            assert missing.is_error and "ISSUE_NOT_FOUND" in missing.content[0].text
    asyncio.run(run())
    with store.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 7


@contextmanager
def live_app(settings):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(create_app(settings), log_level="warning"))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 5
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.01)
            assert server.started
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()


def test_rest_to_mcp_over_http(settings):
    async def run(url):
        async with Client(url + "/mcp") as client:
            tools = (await client.list_tools()).tools
            names = [tool.name for tool in tools]
            assert names == sorted(names) and len(names) == 12
            assert next(t for t in tools if t.name == "jira_search_issues").annotations.read_only_hint
            assert next(t for t in tools if t.name == "jira_get_issue").output_schema
            result = await client.call_tool("jira_search_issues", {"jql": "project = INC"})
            assert not result.is_error and result.structured_content["issues"][0]["key"] == "INC-1"
            blocked = await client.call_tool("jira_add_labels", {"key": "INC-1", "labels": ["disabled"]})
            assert blocked.is_error and "WRITES_DISABLED" in blocked.content[0].text
            fields = await client.read_resource("jira://fields")
            assert "Root Cause Category" in fields.contents[0].text
            detail = await client.read_resource("jira://issue/INC-1")
            assert "changelog" in detail.contents[0].text

    with live_app(settings) as url:
        assert httpx.post(url + API + "/issue", json=CREATE, headers=AUTH).status_code == 201
        asyncio.run(run(url))
