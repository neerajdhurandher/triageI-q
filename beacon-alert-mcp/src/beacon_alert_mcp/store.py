import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from ulid import ULID

from .config import Target, seconds
from .rules import Rule, Severity, ThresholdRule

Status = Literal["pending", "firing", "resolved", "inactive"]

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS alerts (
    seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, fingerprint TEXT NOT NULL,
    rule_id TEXT NOT NULL, rule_version TEXT NOT NULL, name TEXT NOT NULL,
    service TEXT NOT NULL, instance TEXT NOT NULL, severity TEXT NOT NULL, status TEXT NOT NULL,
    value REAL, threshold REAL, starts_ms INTEGER NOT NULL, ends_ms INTEGER, clear_ms INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS active_episode ON alerts(fingerprint)
    WHERE status IN ('pending','firing');
CREATE TABLE IF NOT EXISTS transitions (
    seq INTEGER PRIMARY KEY, alert_id TEXT NOT NULL REFERENCES alerts(id),
    from_state TEXT NOT NULL, to_state TEXT NOT NULL, ts_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS episode_history ON transitions(alert_id,seq);
"""


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Store:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript(SCHEMA)

    @staticmethod
    def observe(db: sqlite3.Connection, rule: Rule, version: str, target: Target, ts: int,
                condition: bool | None, value: float | None) -> None:
        labels = {"service": target.service, "instance": target.instance}
        key = json.dumps([rule.id, labels], sort_keys=True, separators=(",", ":"))
        fingerprint = hashlib.sha256(key.encode()).hexdigest()[:16]
        row = db.execute("SELECT * FROM alerts WHERE fingerprint=? AND status IN ('pending','firing')",
                         (fingerprint,)).fetchone()
        if row is None:
            if not condition:
                return
            alert_id = f"alt_{ULID()}"
            status, start, clear = "pending", ts, None
            db.execute("""INSERT INTO alerts
                (id,fingerprint,rule_id,rule_version,name,service,instance,severity,status,
                 value,threshold,starts_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (alert_id, fingerprint, rule.id, version, rule.name, target.service, target.instance,
                        rule.severity, status, value, rule.threshold if isinstance(rule, ThresholdRule) else None, ts))
            db.execute("INSERT INTO transitions(alert_id,from_state,to_state,ts_ms) VALUES (?,?,?,?)",
                       (alert_id, "inactive", status, ts))
        else:
            alert_id, status, start, clear = row["id"], row["status"], row["starts_ms"], row["clear_ms"]

        after = status
        if status == "pending":
            if condition is not True:
                after = "inactive"
            elif ts - start >= 1000 * seconds(rule.for_time):
                after = "firing"
        elif condition is False:
            clear = ts if clear is None else clear
            if ts - clear >= 1000 * seconds(rule.keep_firing_for):
                after = "resolved"
        else:
            clear = None
        if after != status:
            db.execute("INSERT INTO transitions(alert_id,from_state,to_state,ts_ms) VALUES (?,?,?,?)",
                       (alert_id, status, after, ts))
        db.execute("UPDATE alerts SET status=?, value=?, ends_ms=?, clear_ms=? WHERE id=?",
                   (after, value, ts if after in ("resolved", "inactive") else None, clear, alert_id))

    @staticmethod
    def _public(row: sqlite3.Row) -> dict:
        return {**{k: row[k] for k in ("id", "fingerprint", "rule_id", "rule_version", "name", "service",
                                       "severity", "status", "value", "threshold")},
                "labels": {"service": row["service"], "instance": row["instance"]},
                "starts_at": iso(row["starts_ms"]), "ends_at": iso(row["ends_ms"]) if row["ends_ms"] is not None else None}

    def detail(self, alert_id: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT * FROM alerts WHERE id=?", (alert_id,)).fetchone()
            if row is None:
                raise LookupError(f"ALERT_NOT_FOUND: {alert_id}")
            history = db.execute("SELECT from_state,to_state,ts_ms FROM transitions WHERE alert_id=? ORDER BY seq",
                                 (alert_id,))
            return {**self._public(row), "transitions": [dict(event) for event in history]}

    def alerts(self, status: Status | None = None, service: str | None = None, severity: Severity | None = None,
               rule_id: str | None = None, since: datetime | None = None, until: datetime | None = None,
               limit: int = 100, cursor: str | None = None) -> dict:
        if not 1 <= limit <= 100:
            raise ValueError("LIMIT_EXCEEDED: limit must be 1 to 100")
        if any(dt and dt.utcoffset() is None for dt in (since, until)) or (since and until and since > until):
            raise ValueError("INVALID_TIME_RANGE: use ordered timestamps with time zones")
        if cursor is not None and (not cursor.isascii() or not cursor.isdigit() or len(cursor) > 18):
            raise ValueError("INVALID_CURSOR: expected a page cursor")
        filters = {"status=?": status, "service=?": service, "severity=?": severity, "rule_id=?": rule_id,
                   "starts_ms>=?": int(since.timestamp() * 1000) if since else None,
                   "starts_ms<=?": int(until.timestamp() * 1000) if until else None,
                   "seq<?": int(cursor) if cursor is not None else None}
        terms = {k: v for k, v in filters.items() if v is not None}
        where = " WHERE " + " AND ".join(terms) if terms else ""
        with self.connect() as db:
            rows = db.execute("SELECT * FROM alerts" + where + " ORDER BY seq DESC LIMIT ?",
                              (*terms.values(), limit + 1)).fetchall()
        return {"alerts": [self._public(row) for row in rows[:limit]],
                "next_cursor": str(rows[limit - 1]["seq"]) if len(rows) > limit else None}
