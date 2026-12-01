import asyncio
import json
from unittest.mock import Mock

import pytest

from triageiq import cli, slack
from triageiq.config import load_config
from triageiq.demo import load_demo
from triageiq.jira import SyncResult
from triageiq.store import Store


@pytest.fixture
def incident(tmp_path, monkeypatch):
    monkeypatch.delenv("SHOPSPHERE_CATALOG_PATH", raising=False)
    store = Store(tmp_path / "demo.db", *load_config())
    load_demo(store)
    return store, store.clusters(classification="Critical")[0]["id"]


@pytest.fixture
def connection(monkeypatch):
    http = Mock()
    monkeypatch.setattr(slack.http.client, "HTTPSConnection", lambda host, timeout: http)
    return http


def reply(status, body=b"", retry_after=None):
    response = Mock(status=status)
    response.read.return_value = body
    response.getheader.return_value = retry_after
    return response


def test_preview_is_offline_and_send_survives_restart(incident, connection):
    store, cid = incident
    assert "INC-1423, INC-1424" in slack.notify(store, cid, None)["message"]
    connection.request.assert_not_called()
    with pytest.raises(ValueError, match="only open"):
        slack.notify(store, store.clusters(classification="Noise")[0]["id"], "/test")
    connection.getresponse.return_value = reply(200, b"ok")
    assert slack.notify(store, cid, "/test")["status"] == "sent"
    restarted = Store(store.path, store.rules, store.catalog)
    assert slack.notify(restarted, cid, "/test")["status"] == "already_sent"
    connection.request.assert_called_once()
    call = connection.request.call_args
    assert call.args == ("POST", "/test")
    payload = json.loads(call.kwargs["body"])
    assert payload["blocks"][0]["text"]["text"].startswith("DEMO - not a production alert")
    assert "Low confidence; evidence: CHG-000123" in payload["text"]
    assert "Suggested check:" in payload["text"]
    assert restarted.detail(cid)["alerts"][0]["delivery_status"] == "sent"


def test_sync_delivers_enriched_partial_report(incident, connection, monkeypatch):
    store, cid = incident

    async def jira(_store):
        return SyncResult()

    async def evidence(*args):
        return {"beacon": {"status": "failed", "items": []},
                "humio": {"status": "ok", "items": [{"text": "raw-log-must-stay-local"}]}}

    monkeypatch.setattr(cli, "sync_jira", jira)
    monkeypatch.setattr(cli, "collect_window", evidence)
    connection.getresponse.return_value = reply(200, b"ok")
    asyncio.run(cli.sync_all(store))
    connection.request.assert_not_called()
    result, partial = asyncio.run(cli.sync_all(store, "/test"))
    assert partial and result["slack"][cid]["status"] == "sent"
    text = json.loads(connection.request.call_args.kwargs["body"])["text"]
    assert "Humio: ok | observations: 1" in text and "Beacon: failed" in text
    assert "raw-log-must-stay-local" not in text


def test_retry_after_and_terminal_rejection(incident, connection, monkeypatch):
    store, cid = incident
    sleep = Mock()
    monkeypatch.setattr(slack.time, "sleep", sleep)
    connection.getresponse.side_effect = [reply(429, retry_after="7"), reply(503), reply(403)]
    with pytest.raises(slack.SlackError, match="HTTP 403"):
        slack.notify(store, cid, "/test")
    assert [c.args for c in sleep.call_args_list] == [(7,), (2,)]
    assert store.health()["adapters"]["slack"] == "failed"
    connection.getresponse.side_effect = [reply(200, b"ok")]
    assert slack.notify(store, cid, "/test")["status"] == "sent"


def test_lost_acknowledgement_is_not_reposted(incident, connection):
    store, cid = incident
    connection.getresponse.side_effect = TimeoutError()
    with pytest.raises(slack.DeliveryUnconfirmed):
        slack.notify(store, cid, "/test")
    with pytest.raises(ValueError, match="unconfirmed"):
        slack.notify(store, cid, "/test")
    connection.request.assert_called_once()
    assert store.detail(cid)["alerts"][0]["delivery_status"] == "unconfirmed"


def test_webhook_secret_never_leaves_in_error_or_message(incident, monkeypatch):
    store, cid = incident
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://example.test/services/test-token")
    with pytest.raises(slack.SlackError) as err:
        slack.webhook_path()
    assert "test-token" not in str(err.value)
    detail = store.detail(cid)
    detail["title"] = "At <!channel> https://hooks.slack.com/services/example/example/test-token"
    detail["rca"]["hypotheses"] = []
    text = slack.message(detail, False)["text"]
    assert "test-token" not in text and "<!channel>" not in text
    assert "[REDACTED]" in text and "No supported root-cause hypothesis yet" in text
