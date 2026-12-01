import secrets

import pytest
from pydantic import SecretStr

from humio_log_mcp.config import Settings
from humio_log_mcp.domain import now_ms
from humio_log_mcp.store import Store


@pytest.fixture
def settings(tmp_path):
    return Settings(local_db=tmp_path / "logs.db", ingest_token=SecretStr(secrets.token_hex()),
                    query_token=SecretStr(secrets.token_hex()), mcp_token=SecretStr(secrets.token_hex()))


@pytest.fixture
def store(settings):
    db = Store(settings)
    db.initialize()
    return db


@pytest.fixture
def history():
    anchor = now_ms() // 60_000 * 60_000 - 120_000
    trace = "ab" * 16

    def group(service, entries):
        events = []
        for id, offset, extra in entries:
            attrs = {"host": service + "-1", "version": "1.0", "logger": "demo", "level": "INFO",
                     "message": "checkout", "event.kind": "app", "event_id": id, "trace_id": trace, **extra}
            events.append({"timestamp": anchor + offset, "attributes": attrs})
        return {"tags": {"repo": "shopsphere", "env": "demo", "service": service}, "events": events}

    failure = {"level": "ERROR", "message": "connection refused", "error.type": "TimeoutError",
               "error.message": "upstream timeout", "error.location": "psp:call"}
    return anchor, trace, [
        group("payments-service", [
            ("deploy", 0, {"event.kind": "deploy", "change.id": "CHG-1", "change.kind": "deploy"}),
            ("err1", 10_000, failure), ("err2", 60_000, failure),
        ]),
        group("checkout", [
            ("req", 1_000, {"event.kind": "request", "span_id": "ab" * 8, "request_id": "r1",
                            "http.method": "POST", "http.route": "/checkout", "http.status_code": 200,
                            "duration_ms": 320}),
            ("dep", 9_000, {"event.kind": "dependency", "level": "WARN", "dependency.name": "payments-service",
                            "dependency.outcome": "timeout", "duration_ms": 250}),
        ]),
    ]
