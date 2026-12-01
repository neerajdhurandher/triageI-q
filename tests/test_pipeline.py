import json
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from triageiq.api import create_app
from triageiq.config import load_config
from triageiq.demo import Demo, load_demo, replay
from triageiq.events import canonical, normalize
from triageiq.store import Store


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("SHOPSPHERE_CATALOG_PATH", raising=False)
    return Store(tmp_path / "test.db", *load_config())


def test_offline_roundtrip(store):
    assert load_demo(store) == 3
    reopened = Store(store.path, store.rules, store.catalog)
    assert load_demo(reopened) == 0
    with TestClient(create_app(reopened)) as api:
        rows = api.get("/api/v1/clusters?state=open&class=Critical").json()
        assert len(rows) == 1
        cid = rows[0]["id"]
        detail = api.get(f"/api/v1/clusters/{cid}").json()
        assert detail["event_count"] == 2 and len(detail["alerts"]) == 1
        assert detail["score"] < 70 and "Jira Blocker on tier 0" in " ".join(detail["breakdown"]["overrides"])
        report = api.get(f"/api/v1/clusters/{cid}/rca").json()
        assert report["hypotheses"][0]["evidence"][0]["ref"] == "CHG-000123"
        assert report["hypotheses"][0]["confidence"] == "Low"
        assert api.get("/api/v1/noise/ledger?decision=DEDUPED").json()[0]["cluster_id"] == cid
        for path, text in [("/", "team-payments"), (f"/clusters/{cid}", "CHG-000123"), ("/noise", "DEDUPED")]:
            response = api.get(path)
            assert response.status_code == 200 and text in response.text
        assert api.get("/api/v1/clusters/missing/rca").status_code == 404
    with pytest.raises(ValueError, match="different --db"):
        store.set_mode("jira")


def test_fixture_replay_safety_gate(store):
    metrics = replay(store.rules, store.catalog)
    assert (metrics["pages_before"], metrics["pages_after"], metrics["missed_critical"]) == (3, 1, 0)
    assert metrics["reduction_pct"] == pytest.approx(66.67)
    assert not store.clusters()


def test_escalation_on_merged_event_and_out_of_order_resolution(store):
    issue = Demo.model_validate_json(Path("fixtures/demo.json").read_bytes()).issues[0]
    store.set_mode("jira")
    fields = issue.fields
    fields.priority.name = "Minor"
    store.ingest(normalize(issue, store.catalog))
    cid = store.clusters()[0]["id"]
    assert not store.detail(cid)["alerts"]
    opened = fields.updated
    fields.updated += timedelta(minutes=5)
    fields.priority.name = "Blocker"
    store.ingest(normalize(issue, store.catalog))
    assert store.detail(cid)["class"] == "Critical" and len(store.detail(cid)["alerts"]) == 1
    fields.status.statusCategory.key = "done"
    fields.updated = opened + timedelta(minutes=2)
    store.ingest(normalize(issue, store.catalog))
    assert store.detail(cid)["state"] == "open"
    fields.updated += timedelta(minutes=8)
    store.ingest(normalize(issue, store.catalog))
    assert store.detail(cid)["state"] == "resolved"


def test_redaction_before_storage_and_idempotent_normalization(store):
    issue = Demo.model_validate_json(Path("fixtures/demo.json").read_bytes()).issues[0]
    issue.fields.summary = "<b>checkout</b> for sample@example.org /tmp/test/54 at 10.1.2.3"
    issue.fields.description = ('{"password":"private phrase"}\nAuthorization: Bearer private-token\n'
                                'postgresql://test:private-db@localhost/app\n'
                                '-----BEGIN PRIVATE KEY-----\nprivate-bytes\n-----END PRIVATE KEY-----')
    event = normalize(issue, store.catalog)
    assert canonical(event.normalized_text) == event.normalized_text
    store.set_mode("jira")
    store.ingest(event)
    cid = store.clusters()[0]["id"]
    stored = json.dumps(store.detail(cid))
    for token in ("sample@example.org", "private phrase", "private-token", "private-db", "private-bytes"):
        assert token not in stored
    assert "[REDACTED]" in stored
    html = TestClient(create_app(store)).get(f"/clusters/{cid}").text
    assert "&lt;b&gt;checkout&lt;/b&gt;" in html and "<b>checkout</b>" not in html


def test_distinct_issues_outside_window_and_unknown_services(store):
    issue = Demo.model_validate_json(Path("fixtures/demo.json").read_bytes()).issues[0]
    store.set_mode("jira")
    store.ingest(normalize(issue, store.catalog))
    issue.key = "INC-201"
    issue.fields.updated += timedelta(hours=25)
    store.ingest(normalize(issue, store.catalog))
    issue.fields.components[0].name = "unmapped"
    for key in ("INC-202", "INC-203"):
        issue.key = key
        store.ingest(normalize(issue, store.catalog))
    assert len(store.clusters()) == 4 and len(store.clusters(service="unknown")) == 2
