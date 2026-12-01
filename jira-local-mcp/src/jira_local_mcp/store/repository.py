import json
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

from pydantic import JsonValue

from ..domain import (
    CATEGORIES, FIELDS, PRIORITIES, PROJECTS, RESOLUTIONS, TRANSITIONS,
    Issue, IssueInput, JiraError, LinkType, Page, normalize_custom, stamp,
)
from ..jql import compile_jql


def person(name: str) -> dict[str, str]:
    return {"name": name, "displayName": name.replace("-", " ").title()}


def change(field: str, old: str | None, new: str | None) -> dict:
    return {"field": field, "fromString": old, "toString": new}


def display(value: JsonValue) -> str | None:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("name", "value"):
            if isinstance(value.get(key), str):
                return str(value[key])
    return json.dumps(value, sort_keys=True)


class Store:
    def __init__(self, path: Path, base_url: str):
        self.path = path
        self.base_url = base_url.rstrip("/")

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with db:
                yield db

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(Path(__file__).with_name("schema.sql").read_text())
            db.executemany("INSERT INTO projects(key,name) VALUES (?,?) ON CONFLICT DO NOTHING",
                           [(key, name) for key, (name, _) in PROJECTS.items()])

    @staticmethod
    def row(db: sqlite3.Connection, key: str) -> sqlite3.Row:
        if key.isascii() and key.isdecimal():
            row = db.execute("SELECT * FROM issues WHERE id=?", (key,)).fetchone()
        else:
            row = db.execute("SELECT * FROM issues WHERE key=?", (key.upper(),)).fetchone()
        if row is None:
            raise JiraError("ISSUE_NOT_FOUND", key, 404)
        return row

    @staticmethod
    def record(db, row, actor, operation, items, timestamp):
        db.execute("UPDATE issues SET updated=? WHERE id=?", (timestamp, row["id"]))
        db.execute("INSERT INTO changelog(issue_id,author,created,items_json) VALUES (?,?,?,?)",
                   (row["id"], actor, timestamp, json.dumps(items)))
        db.execute("INSERT INTO audit_log(actor,operation,target,created) VALUES (?,?,?,?)",
                   (actor, operation, row["key"], timestamp))

    @staticmethod
    def cached(db, operation, token):
        if token is not None:
            row = db.execute("SELECT result_json FROM idempotency_keys WHERE operation=? AND key=?",
                             (operation, token)).fetchone()
            if row:
                return json.loads(row[0])
        return None

    @staticmethod
    def remember(db, operation, token, result):
        if token is not None:
            db.execute("INSERT INTO idempotency_keys VALUES (?,?,?)",
                       (operation, token, json.dumps(result)))

    def create(self, data: IssueInput, actor: str, token: str | None = None) -> Issue:
        with self.transaction(write=True) as db:
            cached = self.cached(db, "create", token)
            if cached is not None:
                return Issue.model_validate(cached)
            if data.project not in PROJECTS:
                raise JiraError("PROJECT_NOT_FOUND", data.project, 404, "project")
            if data.issue_type not in PROJECTS[data.project][1]:
                raise JiraError("INVALID_FIELD", "unexpected issue type for project", field="issuetype")
            if data.priority not in PRIORITIES:
                raise JiraError("INVALID_FIELD", "unknown priority", field="priority")
            custom = normalize_custom(data.custom_fields)
            number = db.execute("SELECT next_number FROM projects WHERE key=?", (data.project,)).fetchone()[0]
            db.execute("UPDATE projects SET next_number=next_number+1 WHERE key=?", (data.project,))
            key = f"{data.project}-{number}"
            ts = stamp()
            cursor = db.execute(
                "INSERT INTO issues(key,project_key,issue_type,summary,description,priority,status,"
                "reporter,created,updated,custom_fields_json) VALUES (?,?,?,?,?,?,'Open',?,?,?,?)",
                (key, data.project, data.issue_type, data.summary, data.description, data.priority,
                 actor, ts, ts, json.dumps(custom)))
            issue_id = cursor.lastrowid
            db.execute("INSERT INTO issue_text(rowid,summary,description) VALUES (?,?,?)",
                       (issue_id, data.summary, data.description))
            db.executemany("INSERT INTO issue_components VALUES (?,?)",
                           [(issue_id, c) for c in sorted(set(data.components))])
            db.executemany("INSERT INTO issue_labels VALUES (?,?)",
                           [(issue_id, label) for label in sorted(set(data.labels))])
            row = self.row(db, key)
            self.record(db, row, actor, "create", [change("status", None, "Open")], ts)
            issue = self.issue(db, row)
            self.remember(db, "create", token, issue.model_dump(exclude_none=True))
            return issue

    @staticmethod
    def comments(db, issue_id, since=None):
        rows = db.execute("SELECT * FROM comments WHERE issue_id=? AND created>=? ORDER BY id",
                          (issue_id, stamp(since) if since else ""))
        comments = [{"id": str(r["id"]), "author": person(r["author"]), "body": r["body"],
                     "created": r["created"], "updated": r["created"]} for r in rows]
        return {"total": len(comments), "comments": comments}

    @staticmethod
    def histories(db, issue_id, since=None):
        rows = db.execute("SELECT * FROM changelog WHERE issue_id=? AND created>=? ORDER BY id",
                          (issue_id, stamp(since) if since else ""))
        return {"histories": [{"id": str(r["id"]), "author": person(r["author"]),
                               "created": r["created"], "items": json.loads(r["items_json"])} for r in rows]}

    @staticmethod
    def links(db, issue_id):
        rows = db.execute(
            "SELECT l.type, a.key AS source,b.key AS dest,l.outward FROM issue_links l "
            "JOIN issues a ON a.id=l.outward JOIN issues b ON b.id=l.inward "
            "WHERE l.outward=? OR l.inward=? ORDER BY l.id", (issue_id, issue_id))
        return [{"type": r["type"], "direction": "outward" if r["outward"] == issue_id else "inward",
                 "issue": {"key": r["dest"] if r["outward"] == issue_id else r["source"]}} for r in rows]

    def issue(self, db, row, history=False, fields=None) -> Issue:
        issue_id, project = row["id"], row["project_key"]
        data: dict[str, JsonValue] = {
            "project": {"key": project, "name": PROJECTS[project][0]},
            "issuetype": {"name": row["issue_type"]}, "summary": row["summary"],
            "description": row["description"], "priority": {"name": row["priority"]},
            "status": {"name": row["status"], "statusCategory": {"key": CATEGORIES[row["status"]]}},
            "resolution": {"name": row["resolution"]} if row["resolution"] else None,
            "reporter": person(row["reporter"]), "assignee": person(row["assignee"]) if row["assignee"] else None,
            "created": row["created"], "updated": row["updated"], "resolutiondate": row["resolution_date"],
        }
        custom = json.loads(row["custom_fields_json"])
        for f in FIELDS:
            v = custom.get(f.id)
            data[f.id] = {"value": v} if f.type == "select" and v is not None else v
        if fields is None or "labels" in fields:
            data["labels"] = [r[0] for r in db.execute(
                "SELECT label FROM issue_labels WHERE issue_id=? ORDER BY label", (issue_id,))]
        if fields is None or "components" in fields:
            data["components"] = [{"name": r[0]} for r in db.execute(
                "SELECT component FROM issue_components WHERE issue_id=? ORDER BY component", (issue_id,))]
        if fields is None or "issuelinks" in fields:
            data["issuelinks"] = [{"type": {"name": link["type"]}, link["direction"] + "Issue": link["issue"]}
                                  for link in self.links(db, issue_id)]
        if fields is None or "comment" in fields:
            data["comment"] = self.comments(db, issue_id)
        if fields is not None:
            data = {k: v for k, v in data.items() if k in fields}
        return Issue(id=str(issue_id), key=row["key"], self=f"{self.base_url}/rest/api/2/issue/{issue_id}",
                     fields=data, changelog=self.histories(db, issue_id) if history else None)

    def get(self, key: str, history: bool = False) -> Issue:
        with self.transaction() as db:
            return self.issue(db, self.row(db, key), history)

    def update(self, key: str, patch: dict, actor: str) -> Issue:
        with self.transaction(write=True) as db:
            row = self.row(db, key)
            before = self.issue(db, row)
            scalar = ("summary", "description", "priority", "assignee")
            multi = {"labels": ("issue_labels", "label"), "components": ("issue_components", "component")}
            custom = normalize_custom({k: v for k, v in patch.items() if k not in (*scalar, *multi)})
            for field, value in patch.items():
                if field in custom:
                    continue
                if value is None and field != "assignee":
                    raise JiraError("INVALID_FIELD", f"{field} cannot be null", field=field)
                if field in scalar:
                    if field in ("priority", "assignee") and value is not None:
                        value = value["name"]
                    if field == "priority" and value not in PRIORITIES:
                        raise JiraError("INVALID_FIELD", "unknown priority", field=field)
                    db.execute(f"UPDATE issues SET {field}=? WHERE id=?", (value, row["id"]))
                else:
                    table, col = multi[field]
                    names = {item["name"] for item in value} if field == "components" else set(value)
                    db.execute(f"DELETE FROM {table} WHERE issue_id=?", (row["id"],))
                    db.executemany(f"INSERT INTO {table}(issue_id,{col}) VALUES (?,?)",
                                   [(row["id"], name) for name in sorted(names)])
            if custom:
                updated = json.loads(row["custom_fields_json"]) | custom
                db.execute("UPDATE issues SET custom_fields_json=? WHERE id=?", (json.dumps(updated), row["id"]))
            after = self.issue(db, self.row(db, key))
            items = [change(field, display(before.fields[field]), display(after.fields[field]))
                     for field in patch if before.fields[field] != after.fields[field]]
            if items:
                if any(i["field"] in ("summary", "description") for i in items):
                    db.execute("UPDATE issue_text SET summary=?,description=? WHERE rowid=?",
                               (after.fields["summary"], after.fields["description"], row["id"]))
                self.record(db, row, actor, "update", items, stamp())
            return self.issue(db, self.row(db, key))

    def get_comments(self, key: str, since: datetime | None = None) -> dict:
        with self.transaction() as db:
            return self.comments(db, self.row(db, key)["id"], since)

    def get_history(self, key: str, since: datetime | None = None) -> dict:
        with self.transaction() as db:
            return self.histories(db, self.row(db, key)["id"], since)

    def get_links(self, key: str, types: list[LinkType] | None = None) -> dict:
        with self.transaction() as db:
            links = self.links(db, self.row(db, key)["id"])
            return {"links": [l for l in links if types is None or l["type"] in types]}

    def search(self, jql: str, start: int, maximum: int, fields: list[str] | None, history: bool) -> Page:
        if not 0 <= maximum <= 100 or start < 0 or start >= 2**63:
            raise JiraError("LIMIT_EXCEEDED", "startAt must be nonnegative and maxResults between 0 and 100")
        where, params, order = compile_jql(jql)
        with self.transaction() as db:
            deadline = time.monotonic() + 2
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            try:
                total = db.execute(f"SELECT count(*) FROM issues i WHERE {where}", params).fetchone()[0]
                rows = db.execute(f"SELECT i.* FROM issues i WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
                                  (*params, maximum, start))
                issues = [self.issue(db, row, history, fields) for row in rows]
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_INTERRUPT:
                    raise
                raise JiraError("LIMIT_EXCEEDED", "JQL time limit exceeded") from exc
            return Page(startAt=start, maxResults=maximum, total=total, issues=issues)

    def add_comment(self, key: str, body: str, actor: str, token: str | None = None) -> dict:
        with self.transaction(write=True) as db:
            row = self.row(db, key)
            operation = "comment:" + row["key"]
            cached = self.cached(db, operation, token)
            if cached is not None:
                return cached
            ts = stamp()
            result = self._comment(db, row, body, actor, ts)
            self.remember(db, operation, token, result)
            return result

    def _comment(self, db, row, body, actor, ts):
        cursor = db.execute("INSERT INTO comments(issue_id,author,body,created) VALUES (?,?,?,?)",
                            (row["id"], actor, body, ts))
        self.record(db, row, actor, "comment", [change("comment", None, body)], ts)
        return {"id": str(cursor.lastrowid), "author": person(actor), "body": body, "created": ts, "updated": ts}

    def add_labels(self, key: str, labels: list[str], actor: str) -> Issue:
        with self.transaction(write=True) as db:
            row = self.row(db, key)
            old = {r[0] for r in db.execute("SELECT label FROM issue_labels WHERE issue_id=?", (row["id"],))}
            added = set(labels) - old
            if added:
                db.executemany("INSERT INTO issue_labels VALUES (?,?)", [(row["id"], l) for l in added])
                self.record(db, row, actor, "labels", [
                    change("labels", ", ".join(sorted(old)), ", ".join(sorted(old | added)))], stamp())
            return self.issue(db, self.row(db, key))

    def transition(self, key: str, status: str, resolution: str | None, comment: str | None, actor: str) -> Issue:
        with self.transaction(write=True) as db:
            row = self.row(db, key)
            allowed = TRANSITIONS[row["status"]]
            if status not in allowed:
                raise JiraError("INVALID_TRANSITION", f"allowed from {row['status']}: {', '.join(allowed)}")
            if status == "Resolved" and resolution not in RESOLUTIONS:
                raise JiraError("INVALID_FIELD", f"resolution must be one of {', '.join(RESOLUTIONS)}",
                                field="resolution")
            if status != "Resolved" and resolution is not None:
                raise JiraError("INVALID_FIELD", "resolution is only accepted when resolving", field="resolution")
            ts = stamp()
            new_res, resolved = row["resolution"], row["resolution_date"]
            if status == "Resolved":
                new_res, resolved = resolution, ts
            elif status == "Reopened":
                new_res, resolved = None, None
            items = [change("status", row["status"], status)]
            for name, old, new in (("resolution", row["resolution"], new_res),
                                   ("resolutiondate", row["resolution_date"], resolved)):
                if old != new:
                    items.append(change(name, old, new))
            db.execute("UPDATE issues SET status=?,resolution=?,resolution_date=? WHERE id=?",
                       (status, new_res, resolved, row["id"]))
            self.record(db, row, actor, "transition", items, ts)
            if comment is not None:
                self._comment(db, row, comment, actor, ts)
            return self.issue(db, self.row(db, key), history=True)

    def link(self, source: str, target: str, kind: LinkType, actor: str) -> dict:
        with self.transaction(write=True) as db:
            a, b = self.row(db, source), self.row(db, target)
            if a["id"] == b["id"]:
                raise JiraError("INVALID_FIELD", "cannot link an issue to itself")
            cursor = db.execute("INSERT INTO issue_links(type,outward,inward) VALUES (?,?,?) "
                                "ON CONFLICT DO NOTHING", (kind, a["id"], b["id"]))
            if cursor.rowcount:
                ts = stamp()
                for row, other in ((a, b), (b, a)):
                    self.record(db, row, actor, "link", [change("issuelinks", None, f"{kind}: {other['key']}")], ts)
            return {"type": kind, "from_key": a["key"], "to_key": b["key"]}
