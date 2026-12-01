import json
import sqlite3
import time
from collections import Counter
from contextlib import closing, contextmanager
from importlib.resources import files
from typing import Literal

from .config import Settings
from .domain import DAY, LogError, now_ms, time_range
from .ingest import normalize, unpack
from .query import Call, aggregate_sql, parse

REPOSITORY = "shopsphere"
Time = str | int
Order = Literal["asc", "desc"]
Scope = Literal["host", "service", "trace"]


def check_repo(name: str):
    if name != REPOSITORY:
        raise LogError("NOT_FOUND", "unknown repository", 404)


def event(row: sqlite3.Row) -> dict:
    return {**json.loads(row["attrs"]), "@timestamp": row["ts_ms"], "#repo": row["repo"],
            "#service": row["service"], "#env": row["env"], "event_id": row["event_id"],
            "@rawstring": row["rawstring"]}


class Read:
    def __init__(self, db: sqlite3.Connection, settings: Settings):
        self.db = db
        self.started = time.monotonic()
        self.deadline = self.started + settings.query_timeout_seconds
        self.cap = settings.max_scan_events
        self.scanned = 0

    def budget(self, where: str, params: dict):
        self.scanned = self.db.execute(
            f"SELECT count(*) FROM (SELECT 1 FROM events WHERE {where} LIMIT :scan_limit)",
            {**params, "scan_limit": self.cap + 1}).fetchone()[0]
        if self.scanned > self.cap:
            raise LogError("LIMIT_EXCEEDED", "scan limit exceeded; narrow the time range")

    def check_time(self):
        if time.monotonic() >= self.deadline:
            raise LogError("QUERY_TIMEOUT", "query timed out; narrow the time range", 408)

    def result(self, *, truncated: bool = False, **values):
        self.check_time()
        return {**values, "truncated": truncated, "scanned_events": self.scanned,
                "duration_ms": round((time.monotonic() - self.started) * 1000)}

    def by_id(self, event_id: str) -> sqlite3.Row:
        row = self.db.execute("SELECT rowid, * FROM events WHERE event_id=?", (event_id,)).fetchone()
        if row is None:
            raise LogError("NOT_FOUND", "unknown event", 404)
        self.scanned += 1
        return row


class Store:
    def __init__(self, settings: Settings):
        self.settings = settings

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.settings.local_db, timeout=min(5, self.settings.query_timeout_seconds))
        db.row_factory = sqlite3.Row
        return db

    def initialize(self):
        self.settings.local_db.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(files(__package__).joinpath("schema.sql").read_text())

    @contextmanager
    def read(self):
        with closing(self.connect()) as db:
            q = Read(db, self.settings)
            db.set_progress_handler(lambda: int(time.monotonic() >= q.deadline), 500)
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            try:
                yield q
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT:
                    raise LogError("QUERY_TIMEOUT", "query timed out; narrow the time range", 408) from exc
                raise

    def ingest(self, body: object) -> dict:
        groups = unpack(body)
        accepted = index = 0
        errors = []
        counts: Counter = Counter()
        with closing(self.connect()) as db, db:
            for group in groups:
                for item in group["events"]:
                    try:
                        values = normalize(group.get("tags"), item)
                    except ValueError as exc:
                        errors.append({"index": index, "reason": str(exc)})
                        tags = group.get("tags")
                        label = tags.get("service") if isinstance(tags, dict) else None
                        service = label if isinstance(label, str) and label.isascii() else "(invalid)"
                        counts[service, "rejected"] += 1
                    else:
                        added = db.execute(
                            "INSERT INTO events(event_id, ts_ms, repo, service, env, attrs, rawstring)"
                            " VALUES(?,?,?,?,?,?,?) ON CONFLICT(event_id) DO NOTHING", values).rowcount
                        accepted += added
                        counts[values[3], "accepted"] += added
                    index += 1
            minute = now_ms() // 60_000
            db.executemany("INSERT INTO ingest_stats VALUES(?,?,?,?) ON CONFLICT(minute, service)"
                           " DO UPDATE SET accepted=accepted+excluded.accepted, rejected=rejected+excluded.rejected",
                           [(minute, s, counts[s, "accepted"], counts[s, "rejected"]) for s in {s for s, _ in counts}])
        return {"accepted": accepted, "rejected": len(errors), "errors": errors}

    def expire(self) -> int:
        cutoff = now_ms() - self.settings.retention_days * DAY
        with closing(self.connect()) as db, db:
            n = db.execute("DELETE FROM events WHERE rowid IN (SELECT rowid FROM events"
                           " WHERE repo=? AND ts_ms<? LIMIT 1000)", (REPOSITORY, cutoff)).rowcount
            db.execute("DELETE FROM ingest_stats WHERE minute < ?", (cutoff // 60_000,))
            return n

    def health(self) -> dict:
        with closing(self.connect()) as db:
            size = db.execute("PRAGMA page_size").fetchone()[0] * db.execute("PRAGMA page_count").fetchone()[0]
            oldest = db.execute("SELECT min(ts_ms) FROM events WHERE repo=?", (REPOSITORY,)).fetchone()[0]
            rate = db.execute("SELECT coalesce(sum(accepted),0) FROM ingest_stats WHERE minute=?",
                              (now_ms() // 60_000 - 1,)).fetchone()[0]
        return {"status": "ok", "database_bytes": size, "oldest_ts_ms": oldest, "accepted_last_full_minute": rate}

    def query(self, query: str, start: Time, end: Time, repository: str = REPOSITORY,
              limit: int = 200, order: Order = "asc", mode: str = "auto",
              chart: Call | None = None, series_field: str | None = None) -> dict:
        check_repo(repository)
        if not 1 <= limit <= 1000:
            raise LogError("LIMIT_EXCEEDED", "event limit must be 1..1000")
        lo, hi = time_range(start, end)
        with self.read() as q:
            plan = parse(query)
            if mode in {"search", "chart"} and plan.aggregate or mode == "aggregate" and not plan.aggregate:
                raise LogError("INVALID_QUERY", f"unexpected query shape for {mode}")
            agg = chart or plan.aggregate
            base = "repo=:repo AND ts_ms BETWEEN :lo AND :hi"
            plan.params.update(repo=repository, lo=lo, hi=hi)
            selection = "*"
            cap = limit
            direction = "DESC" if order == "desc" else "ASC"
            suffix = f"ORDER BY ts_ms {direction}, rowid {direction}"
            columns: list[str] = []
            if agg:
                columns, selection, suffix = aggregate_sql(plan, agg, series_field)
                cap = 10_000
            q.budget(base, plan.params)
            cursor = q.db.execute(f"SELECT {selection} FROM events WHERE {base} AND ({plan.where})"
                                  f" {suffix} LIMIT :cap", {**plan.params, "cap": cap + 1})
            rows = []
            truncated = False
            for row in cursor:
                if len(rows) == cap:
                    truncated = True
                    break
                rows.append(dict(zip(columns, row)) if agg else event(row))
                q.check_time()
            if chart:
                buckets: dict[int, dict] = {}
                for row in rows:
                    key = str(row["series"]) if series_field else columns[-1]
                    buckets.setdefault(row["t"], {})[key] = row[columns[-1]]
                return q.result(buckets=[{"t": t, "series": s} for t, s in buckets.items()], truncated=truncated)
            data = {"columns": columns, "rows": rows} if agg else {"events": rows}
            return q.result(**data, truncated=truncated)

    def timechart(self, query: str, start: Time, end: Time, span: str, function: str, series_field: str | None):
        metric = parse(function)
        if metric.where != "1" or not metric.aggregate:
            raise LogError("INVALID_QUERY", "expected one aggregate function")
        chart = Call("timeChart", [("span", span), ("function", metric.aggregate)])
        return self.query(query, start, end, mode="chart", chart=chart, series_field=series_field)

    def get(self, event_id: str):
        with self.read() as q:
            return q.result(event=event(q.by_id(event_id)))

    def trace(self, trace_id: str, start: Time = "8d", end: Time = "now"):
        lo, hi = time_range(start, end)
        with self.read() as q:
            where = "trace_id=:trace AND ts_ms BETWEEN :lo AND :hi"
            params = {"trace": trace_id, "lo": lo, "hi": hi}
            q.budget(where, params)
            if not q.scanned:
                raise LogError("NOT_FOUND", "unknown trace in this time range", 404)
            rows = [event(r) for r in q.db.execute(
                f"SELECT * FROM events WHERE {where} ORDER BY ts_ms, rowid LIMIT 1000", params)]
            return q.result(events=rows, services=list(dict.fromkeys(r["#service"] for r in rows)),
                            first_error=next((r for r in rows if r["level"] in ("ERROR", "FATAL")), None),
                            truncated=q.scanned > len(rows))

    def context(self, event_id: str, before: int, after: int, same: Scope):
        if min(before, after) < 0 or before + after + 1 > 1000:
            raise LogError("LIMIT_EXCEEDED", "context must contain 1..1000 events")
        col = {"host": "host", "service": "service", "trace": "trace_id"}[same]
        with self.read() as q:
            row = q.by_id(event_id)

            def neighbors(op, order, count):
                return [event(r) for r in q.db.execute(
                    f"SELECT * FROM events WHERE {col}=? AND (ts_ms,rowid) {op} (?,?)"
                    f" ORDER BY ts_ms {order}, rowid {order} LIMIT ?",
                    (row[col], row["ts_ms"], row["rowid"], count))]

            left = neighbors("<", "DESC", before)
            right = neighbors(">", "ASC", after)
            q.scanned += len(left) + len(right)
            if q.scanned > q.cap:
                raise LogError("LIMIT_EXCEEDED", "context exceeds scan limit")
            return q.result(events=[*reversed(left), event(row), *right])

    def fields(self, start: Time, end: Time, service: str | None = None, repository: str = REPOSITORY):
        check_repo(repository)
        lo, hi = time_range(start, end)
        where = "repo=:repo AND ts_ms BETWEEN :lo AND :hi"
        params = {"repo": repository, "lo": lo, "hi": hi, "service": service}
        if service is not None:
            where += " AND service=:service"
        with self.read() as q:
            q.budget(where, params)
            catalog = {}
            for row in q.db.execute(f"SELECT * FROM events WHERE {where} ORDER BY ts_ms, rowid", params):
                for name, value in event(row).items():
                    if name not in catalog:
                        if len(catalog) == 10_000:
                            raise LogError("LIMIT_EXCEEDED", "field catalog exceeds 10000 names")
                        kind = {str: "string", int: "number", float: "number", bool: "boolean",
                                list: "array", dict: "object", type(None): "null"}[type(value)]
                        catalog[name] = {"name": name, "type": kind, "example": value}
                q.check_time()
            return q.result(fields=[catalog[k] for k in sorted(catalog)])
