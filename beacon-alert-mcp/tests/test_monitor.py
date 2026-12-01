import asyncio
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from beacon_alert_mcp.config import Settings, Target, load_targets
from beacon_alert_mcp.monitor import Monitor
from beacon_alert_mcp.rules import RulePack
from beacon_alert_mcp.store import Store

PACK = Path(__file__).resolve().parents[1] / "rules/legacy-noisy.yaml"
TARGET = Target(service="shipping-service", instance="shipping-1", url="http://shipping-1:8087")


def test_scrape_flap_recovery_and_persistence(tmp_path):
    states = iter([(200, 0.70), (503, 0.71), (200, 0.2), (503, 0.81)])
    code, disk = next(states)

    def respond(request):
        assert request.url.host == "shipping-1"
        if request.url.path == "/health/ready":
            return httpx.Response(code)
        assert request.url.path == "/metrics"
        return httpx.Response(200, text=f'disk_usage_ratio{{mount="/"}} {disk}\ndisk_usage_ratio{{mount="/other"}} 1\n')

    pack = RulePack.load(PACK)
    store = Store(tmp_path / "alerts.db")
    store.initialize()
    monitor = Monitor([TARGET], pack, store)

    async def run():
        nonlocal code, disk
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            await monitor.tick(client, 0)
            assert store.alerts()["alerts"] == []
            for ts in (15_000, 30_000, 45_000):
                code, disk = next(states)
                await monitor.tick(client, ts)

    asyncio.run(run())
    reopened = Store(store.path)
    page = reopened.alerts(rule_id="shipping-disk-usage", limit=1)
    new = page["alerts"][0]
    old = reopened.alerts(rule_id="shipping-disk-usage", limit=1, cursor=page["next_cursor"])["alerts"][0]
    assert new["id"] != old["id"] and new["fingerprint"] == old["fingerprint"]
    assert new["status"] == "firing" and new["value"] == 0.81 and new["rule_version"] == pack.version
    assert [(t["to_state"], t["ts_ms"]) for t in reopened.detail(old["id"])["transitions"]] == [
        ("pending", 15_000), ("firing", 15_000), ("resolved", 30_000)]
    assert len(reopened.alerts(status="resolved")["alerts"]) == 2
    target, = monitor.health()["targets"]
    assert (target["up"], target["ok"], target["status_code"]) == (1, False, 503)


def test_pending_and_recovery_timers_ignore_unknown_as_recovery(tmp_path):
    rule = RulePack.load(PACK).rules["shipping-disk-usage"].model_copy(
        update={"for_time": "30s", "keep_firing_for": "15s"})
    store = Store(tmp_path / "alerts.db")
    store.initialize()
    with store.connect() as db:
        for ts, condition in [(0, True), (15, False), (30, True), (45, True), (60, True), (75, False),
                              (90, None), (105, False), (120, False)]:
            store.observe(db, rule, "test", TARGET, ts * 1000, condition, None)
    latest, canceled = store.alerts()["alerts"]
    assert canceled["status"] == "inactive"
    assert [(t["to_state"], t["ts_ms"]) for t in store.detail(latest["id"])["transitions"]] == [
        ("pending", 30000), ("firing", 60000), ("resolved", 120000)]


def test_bad_scrapes_do_not_resolve_an_alert_or_follow_redirects(tmp_path):
    pack = RulePack.load(PACK)
    store = Store(tmp_path / "alerts.db")
    store.initialize()
    monitor = Monitor([TARGET], pack, store)
    replies = iter([httpx.Response(200, text='disk_usage_ratio{mount="/"} 0.9\n'),
                    httpx.Response(200, text="disk_usage_ratio broken\n"),
                    httpx.Response(302, headers={"location": "http://not-in-catalog.invalid/"})])

    def respond(request):
        assert request.url.host == "shipping-1"
        return httpx.Response(204) if request.url.path == "/health/ready" else next(replies)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            await monitor.tick(client, 0)
            await monitor.tick(client, 60_000)
            assert monitor.results[0]["up"] == 0 and monitor.results[0]["scrape_error"]
            assert store.alerts()["alerts"][0]["value"] == 0.9
            await monitor.tick(client, 75_000)
            assert monitor.results[0]["scrape_error"] == "HTTP 302"
            row, = store.alerts(status="firing")["alerts"]
            assert row["value"] is None

    asyncio.run(run())


def test_catalog_and_rule_validation(tmp_path):
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("""services:
    - {name: real, instances: [{id: real-1, url: 'http://localhost:9090'}]}
    - {name: alias, virtual: true, instances: [{id: real-1, url: 'http://localhost:9090'}]}
""")
    assert [t.service for t in load_targets(catalog)] == ["real"]
    rules = tmp_path / "rules.yaml"
    rules.write_text(PACK.read_text().replace("/health/ready", "https://not-in-catalog.invalid/"))
    with pytest.raises(ValidationError, match="health/ready"):
        RulePack.load(rules)
    rules.write_bytes(PACK.read_bytes() * 2)
    with pytest.raises(ValueError, match="unique IDs"):
        RulePack.load(rules)
    with pytest.raises(ValidationError):
        Settings(scrape_interval="0s")
