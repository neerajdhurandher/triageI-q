import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import uuid4

from .config import Catalog, Rules
from .events import Change, Event, redact, utc
from .ranking import SEVERITY, build_report, proximity, rank

Mode = Literal["demo", "jira"]


class Store:
    def __init__(self, path: Path, rules: Rules, catalog: Catalog):
        self.path, self.rules, self.catalog = path, rules, catalog
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript(Path(__file__).with_name("schema.sql").read_text())

    @contextmanager
    def connection(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
        finally:
            db.close()

    def set_mode(self, mode: Mode) -> None:
        with self.connection(True) as db:
            db.execute("INSERT OR IGNORE INTO meta VALUES ('mode',?)", (mode,))
            existing = db.execute("SELECT value FROM meta WHERE name='mode'").fetchone()[0]
            if existing != mode:
                raise ValueError(f"database is in {existing} mode; use a different --db for {mode}")

    def watermark(self) -> str | None:
        with self.connection() as db:
            row = db.execute("SELECT value FROM meta WHERE name='jira_watermark'").fetchone()
            return row[0] if row else None

    def sync_status(self, status: str, watermark: str | None = None) -> None:
        with self.connection(True) as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('jira_sync',?)", (status,))
            if status == "ok":
                db.execute("INSERT OR REPLACE INTO meta VALUES ('jira_last_success',?)", (utc(datetime.now(UTC)),))
                if watermark:
                    db.execute("INSERT INTO meta VALUES ('jira_watermark',?) ON CONFLICT(name) DO UPDATE SET "
                               "value=max(meta.value,excluded.value)", (watermark,))

    def health(self) -> dict:
        with self.connection() as db:
            meta = dict(db.execute("SELECT name,value FROM meta"))
        return {"status": "ok", "mode": meta.get("mode", "empty"),
                "adapters": {"jira": {"last_sync": meta.get("jira_sync", "not_run"),
                                      "last_success_at": meta.get("jira_last_success")},
                             "humio": meta.get("humio_last_query", "not_queried"),
                             "beacon": meta.get("beacon_last_query", "not_queried"),
                             "changes": "fixture" if meta.get("mode") == "demo" else "not_connected",
                             "slack": meta.get("slack_last_delivery", "dry_run")}}

    def claim_slack(self, cid: str) -> bool:
        with self.connection(True) as db:
            row = db.execute("SELECT a.delivery_status FROM alerts a JOIN clusters c ON c.id=a.cluster_id "
                             "WHERE c.id=? AND c.state='open' AND c.class IN ('Critical','Blocker')", (cid,)).fetchone()
            if not row:
                raise ValueError("only open Critical/Blocker alerts can be sent")
            if row[0] == "sent":
                return False
            if row[0] not in ("dry_run", "failed"):
                raise ValueError(f"Slack delivery is {row[0]}; check Slack before retrying")
            db.execute("UPDATE alerts SET delivery_status='sending' WHERE cluster_id=?", (cid,))
            return True

    def finish_slack(self, cid: str, status: Literal["sent", "failed", "unconfirmed"]) -> None:
        with self.connection(True) as db:
            if not db.execute("UPDATE alerts SET delivery_status=? WHERE cluster_id=? AND delivery_status='sending'",
                              (status, cid)).rowcount:
                raise ValueError("Slack delivery has no active claim")
            db.execute("INSERT OR REPLACE INTO meta VALUES ('slack_last_delivery',?)", (status,))

    def save_evidence(self, window: dict, cid: str | None = None) -> None:
        with self.connection(True) as db:
            for name in ("humio", "beacon"):
                db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (name+"_last_query", window[name]["status"]))
            if cid:
                row = db.execute("SELECT report FROM rca_runs WHERE cluster_id=?", (cid,)).fetchone()
                if not row:
                    raise ValueError("cluster has no RCA report")
                report = json.loads(row[0])
                report["live_evidence"] = window
                report["collector_status"].update(log=window["humio"]["status"], beacon=window["beacon"]["status"])
                db.execute("UPDATE rca_runs SET report=? WHERE cluster_id=?", (json.dumps(report), cid))

    def load_changes(self, changes: list[Change]) -> None:
        with self.connection(True) as db:
            db.executemany("INSERT INTO changes VALUES (?,?,?,?) ON CONFLICT(id) DO NOTHING", (
                (c.id, self.catalog.resolve([c.service]), redact(c.summary), utc(c.occurred_at)) for c in changes
            ))

    def ingest(self, event: Event) -> bool:
        r = self.rules
        service = self.catalog.get(event.service)
        owner = service.owner_team if service else "unassigned"
        dt = datetime.fromisoformat(event.occurred_at)
        window = timedelta(hours=r.cluster_window_hours)
        with self.connection(True) as db:
            if db.execute("SELECT 1 FROM events WHERE id=?", (event.id,)).fetchone():
                return False
            # Keep revisions on the same incident; otherwise match an exact fingerprint in the window.
            row = db.execute("SELECT cluster_id FROM events WHERE key=? AND service=? ORDER BY occurred_at DESC LIMIT 1",
                             (event.key, event.service)).fetchone()
            reason = "Updated Jira issue"
            if not row:
                row = db.execute("SELECT id FROM clusters WHERE fingerprint=? AND last_seen>=? AND first_seen<=? "
                                 "ORDER BY last_seen DESC,id LIMIT 1",
                                 (event.fingerprint, utc(dt-window), utc(dt+window))).fetchone()
                reason = "Matching service and canonical signature inside the cluster window"
            cid = row[0] if row else "c_" + uuid4().hex
            if not row:
                db.execute("INSERT INTO clusters(id,fingerprint,service,owner,title,first_seen,last_seen) "
                           "VALUES (?,?,?,?,?,?,?)", (cid, event.fingerprint, event.service, owner, event.title,
                                                      event.occurred_at, event.occurred_at))
            db.execute("INSERT INTO events VALUES (:id,:key,:service,:title,:body,:severity,:status,:occurred_at,"
                       ":fingerprint,:normalized_text,:cid)", {**asdict(event), "cid": cid})
            members = db.execute("SELECT * FROM events WHERE cluster_id=? ORDER BY occurred_at,id", (cid,)).fetchall()
            latest = {m["key"]: m for m in members}
            state = "resolved" if all(m["status"] == "resolved" for m in latest.values()) else "open"
            first, last = members[0]["occurred_at"], members[-1]["occurred_at"]
            end = datetime.fromisoformat(last)
            cutoff = end - timedelta(minutes=15)
            rate, prior = db.execute(
                "SELECT COUNT(*) FILTER(WHERE occurred_at>?),COUNT(*) FILTER(WHERE occurred_at<=?) "
                "FROM events WHERE fingerprint=? AND occurred_at>? AND occurred_at<=?",
                (utc(cutoff), utc(cutoff), members[-1]["fingerprint"], utc(cutoff-timedelta(days=1)), last)
            ).fetchone()
            upstream = [d.service for d in service.depends_on if d.kind != "control"] if service else []
            scope = [event.service, *upstream] if service else []
            placeholders = ",".join("?" for _ in scope)
            changes = db.execute(f"SELECT * FROM changes WHERE service IN ({placeholders}) AND occurred_at BETWEEN ? "
                                 "AND ? ORDER BY occurred_at DESC,id",
                                 (*scope, utc(datetime.fromisoformat(first)-timedelta(minutes=r.lookback_minutes)),
                                  first)).fetchall()
            signal, ref = max(((proximity(first, c["occurred_at"], r.change_tau_minutes) *
                                (1 if c["service"] == event.service else 0.7), c["id"]) for c in changes),
                              default=(0.0, None))
            severity = max((m["severity"] for m in members), key=SEVERITY.__getitem__)
            result = rank(r, severity, service.tier if service else None, self.catalog.dependents(event.service),
                          rate, prior/96, sum(k.startswith("SUP-") for k in latest), signal, ref,
                          any(c["service"] == event.service for c in changes))
            label = result["classification"]
            db.execute("UPDATE clusters SET first_seen=?,last_seen=?,title=?,event_count=?,owner=?,state=?,class=?,"
                       "score=? WHERE id=?", (first, last, members[0]["title"], len(members), owner, state, label,
                                              result["score"], cid))
            now = utc(datetime.now(UTC))
            db.execute("INSERT INTO scores(cluster_id,breakdown) VALUES (?,?)", (cid, json.dumps(result)))
            db.execute("INSERT INTO ledger VALUES (?,?,?,?,?,?)",
                       (event.id, cid, "DEDUPED" if row else "NONE", reason if row else "New cluster", r.rule_version, now))
            if state == "open" and label in ("Blocker", "Critical"):
                new_alert = db.execute("INSERT INTO alerts VALUES (?,'new','dry_run',?,?) ON CONFLICT DO NOTHING",
                                       (cid, now, f"[{label}] {event.service}: {members[0]['title']}"))
                if new_alert.rowcount:
                    mode = db.execute("SELECT value FROM meta WHERE name='mode'").fetchone()[0]
                    report = build_report(cid, event.service, owner, first, members, changes, r, mode, now)
                    db.execute("INSERT INTO rca_runs VALUES (?,?)", (cid, json.dumps(report)))
            return True

    def clusters(self, classification: str | None = None, service: str | None = None,
                 state: str | None = None) -> list[dict]:
        where, params = [], []
        for field, value in (("class", classification), ("service", service), ("state", state)):
            if value is not None:
                where.append(field + "=?")
                params.append(value)
        clause = " WHERE " + " AND ".join(where) if where else ""
        with self.connection() as db:
            return [dict(row) for row in db.execute("SELECT * FROM clusters" + clause +
                                                    " ORDER BY score DESC, last_seen DESC, id", params)]

    def detail(self, cid: str) -> dict | None:
        with self.connection() as db:
            cluster = db.execute("SELECT * FROM clusters WHERE id=?", (cid,)).fetchone()
            if not cluster:
                return None
            breakdown = db.execute("SELECT breakdown FROM scores WHERE cluster_id=? ORDER BY id DESC LIMIT 1",
                                   (cid,)).fetchone()
            report = db.execute("SELECT report FROM rca_runs WHERE cluster_id=?", (cid,)).fetchone()
            members = db.execute("SELECT * FROM events WHERE cluster_id=? ORDER BY occurred_at,id", (cid,))
            alerts = db.execute("SELECT * FROM alerts WHERE cluster_id=?", (cid,))
            return {**dict(cluster), "members": [dict(m) for m in members], "breakdown": json.loads(breakdown[0]),
                    "rca": json.loads(report[0]) if report else None, "alerts": [dict(a) for a in alerts]}

    def ledger(self, decision: str | None = None) -> list[dict]:
        with self.connection() as db:
            return [dict(row) for row in db.execute("SELECT * FROM ledger WHERE (? IS NULL OR decision=?) "
                                                    "ORDER BY created_at DESC,event_id", (decision, decision))]
