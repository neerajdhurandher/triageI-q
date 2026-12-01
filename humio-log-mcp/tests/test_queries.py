import pytest

from humio_log_mcp.domain import DAY, LogError, now_ms, time_range
from humio_log_mcp.store import Store


def test_incident_evidence(store, history):
    t, trace, groups = history
    assert store.ingest(groups)["accepted"] == 5
    end = t + 60_000
    sig = "#service=payments-service level=ERROR | groupBy([error.type,error.location], function=[count(),min(@timestamp)])"
    assert store.query(sig, t - 7 * DAY, t - 1)["rows"] == []
    assert store.query(sig, t, end)["rows"] == [
        {"error.type": "TimeoutError", "error.location": "psp:call", "_count": 2, "min(@timestamp)": t + 10_000}]
    dep = "event.kind=dependency dependency.outcome!=success | groupBy([#service,dependency.name], function=[count(),min(@timestamp)])"
    assert store.query(dep, t, end)["rows"] == [
        {"#service": "checkout", "dependency.name": "payments-service", "_count": 1, "min(@timestamp)": t + 9_000}]
    assert store.timechart("level=ERROR", t, end, "1m", "count()", "#service")["buckets"] == [
        {"t": t, "series": {"payments-service": 1}}, {"t": end, "series": {"payments-service": 1}}]
    search = store.query('not level=INFO and ("connection refused" or duration_ms>=250)', t, end, limit=2)
    assert [r["event_id"] for r in search["events"]] == ["dep", "err1"]
    assert search["truncated"] and search["scanned_events"] == 5
    assert [r["event_id"] for r in store.query("event.kind=deploy or event.kind=config", t, end)["events"]] == ["deploy"]
    path = store.trace(trace, t, end)
    assert path["services"] == ["payments-service", "checkout"] and path["first_error"]["event_id"] == "err1"
    assert [r["event_id"] for r in path["events"]] == ["deploy", "req", "dep", "err1", "err2"]
    assert [r["event_id"] for r in store.context("err1", 1, 1, "host")["events"]] == ["deploy", "err1", "err2"]
    assert [r["event_id"] for r in store.context("err1", 1, 0, "trace")["events"]] == ["dep", "err1"]
    assert store.query("error.message=*time* | count()", t, end)["rows"] == [{"_count": 2}]
    fields = store.fields(t, end, "checkout")["fields"]
    assert {"name": "duration_ms", "type": "number", "example": 320} in fields
    assert not any(f["name"] == "error.location" for f in fields)


def test_retention_and_deduplication_across_restart(store, settings, history):
    _, _, groups = history
    events = groups[0]["events"]
    events[0]["timestamp"] = now_ms() - 9 * DAY
    events[1]["timestamp"] = now_ms() - 7 * DAY
    assert store.ingest(groups)["accepted"] == 5
    reopened = Store(settings)
    reopened.initialize()
    assert reopened.ingest(groups) == {"accepted": 0, "rejected": 0, "errors": []}
    assert reopened.expire() == 1
    assert reopened.get("err1")["event"]["level"] == "ERROR"
    with pytest.raises(LogError, match="NOT_FOUND"):
        reopened.get("deploy")
    assert reopened.query('"checkout" | count()', "8d", "now")["rows"] == [{"_count": 2}]


def test_scan_and_time_bounds(store, settings, history):
    t, _, groups = history
    store.ingest(groups)
    small = Store(settings.model_copy(update={"max_scan_events": 2}))
    with pytest.raises(LogError, match="LIMIT_EXCEEDED"):
        small.query("count()", t, t + 60_000)
    assert not small.query("*", t, t + 1000, limit=2)["truncated"]
    with pytest.raises(LogError, match="QUERY_TIMEOUT"):
        Store(settings.model_copy(update={"query_timeout_seconds": 1e-10})).query("*", t, t + 60_000)
    lo, hi = time_range("8d", "now")
    assert hi - lo == 8 * DAY
    assert time_range("2026-01-01T01:00:00+01:00", "2026-01-01T00:00:00Z")[0] == 1767225600000
    for bad in [("9d", "now"), (100, 99), ("yesterday", "now")]:
        with pytest.raises(LogError, match="INVALID_TIME_RANGE"):
            time_range(*bad)


@pytest.mark.parametrize(("query", "error"), [
    ("level=", "INVALID_QUERY.*position"), ("unsupported()", "UNSUPPORTED_QUERY.*unsupported"),
    ("level=ERROR | percentile(duration_ms)", "UNSUPPORTED_QUERY.*percentile"),
    ('level="INFO\\q"', "INVALID_QUERY"), ("timeChart(1)", "INVALID_QUERY"),
])
def test_malformed_and_unsupported_queries(store, query, error):
    with pytest.raises(LogError, match=error):
        store.query(query, "1h", "now")
