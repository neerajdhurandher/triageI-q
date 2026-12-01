"""Change management for shopsphere-ops: deploys, rollbacks, config, flags, migrations, faults and traffic."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import uuid
from typing import Any

import httpx
import yaml

from shopsphere_common.app import ServiceContext
from shopsphere_common.catalog import Instance, ServiceEntry
from shopsphere_common.db import Database
from shopsphere_common.errors import ApiError
from shopsphere_common.ids import iso_s, new_id

from .config import OpsConfig

SCHEMA = """
CREATE TABLE IF NOT EXISTS changes (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, service TEXT NOT NULL, kind TEXT NOT NULL,
  summary TEXT NOT NULL, version_from TEXT, version_to TEXT, author TEXT, notes TEXT, started_at TEXT NOT NULL,
  occurred_at TEXT, sort_at TEXT NOT NULL, status TEXT NOT NULL, detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_changes_sort ON changes (sort_at, seq);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, actor TEXT, action TEXT NOT NULL, service TEXT, detail TEXT
);
CREATE TABLE IF NOT EXISTS scenario_runs (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

CHANGE_KINDS = ("deploy", "rollback", "config", "feature_flag", "migration")
_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*$")
_UNITS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, None: 1}


def parse_duration(value: Any, default: float | None = None) -> float | None:
    """Seconds from a number or a string such as `20s`, `12m` or `1h`."""
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return float(value)
    match = _DURATION.match(str(value))
    if not match:
        raise ApiError(400, "invalid_duration", f"cannot read duration {value!r}")
    return float(match.group(1)) * _UNITS[match.group(2)]


class AdminCallError(Exception):
    def __init__(self, instance: str, status: int, body: str):
        super().__init__(f"{instance} answered HTTP {status}: {body[:200]}")
        self.instance = instance
        self.status = status


class Control:
    def __init__(self, ctx: ServiceContext, db: Database, cfg: OpsConfig):
        self.ctx = ctx
        self.db = db
        self.cfg = cfg
        self._profile_lock = asyncio.Lock()

    # -- service and instance lookup

    def entry(self, service: str) -> ServiceEntry:
        try:
            return self.ctx.catalog.get(service)
        except KeyError:
            raise ApiError(404, "unknown_service", f"unknown service {service}") from None

    def targets(self, service: str, instance: str | None = None) -> list[Instance]:
        entry = self.entry(service)
        if entry.virtual:
            # A virtual dependency such as external-psp is served by a real process with the same instance id.
            ids = {i.id for i in entry.instances}
            found = [i for e in self.ctx.catalog.entries() if not e.virtual for i in e.instances if i.id in ids]
        else:
            found = list(entry.instances)
        if instance:
            found = [i for i in found if i.id == instance]
        if not found:
            raise ApiError(404, "unknown_instance", f"no instance of {service} matches")
        return found

    async def admin(self, inst: Instance, method: str, path: str, body: dict | None = None, params: dict | None = None) -> dict:
        try:
            resp = await self.ctx.http().request(
                method, inst.url + path, json=body, params=params,
                headers={"X-Admin-Token": self.ctx.settings.admin_token or ""}, timeout=5.0,
            )
        except httpx.HTTPError as exc:
            raise AdminCallError(inst.id, 0, f"{type(exc).__name__}: {exc}") from exc
        if resp.status_code >= 400:
            raise AdminCallError(inst.id, resp.status_code, resp.text)
        return resp.json()

    async def running_version(self, service: str) -> str:
        for inst in self.targets(service):
            try:
                resp = await self.ctx.http().get(inst.url + "/version", timeout=2.0)
                if resp.status_code == 200:
                    return resp.json()["version"]
            except httpx.HTTPError:
                continue
        return self.entry(service).version

    # -- change records

    async def _create_change(self, service: str, kind: str, summary: str, *, version_from: str | None = None,
                             version_to: str | None = None, author: str | None = None, notes: str | None = None,
                             status: str = "in_progress", detail: dict | None = None) -> dict:
        started = iso_s()

        def tx(c):
            cur = c.execute(
                "INSERT INTO changes (id, service, kind, summary, version_from, version_to, author, notes, started_at, sort_at, status, detail)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"tmp-{uuid.uuid4().hex}", service, kind, summary, version_from, version_to, author, notes, started, started, status,
                 json.dumps(detail or {})),
            )
            cid = f"CHG-{cur.lastrowid:06d}"
            c.execute("UPDATE changes SET id = ? WHERE seq = ?", (cid, cur.lastrowid))
            return cid

        async with self.db.connection() as conn:
            cid = await conn.run_tx(tx)
        return await self.get_change(cid)

    async def _finish_change(self, change: dict, status: str, error: str | None = None) -> dict:
        occurred = iso_s()
        detail = dict(change.get("detail") or {})
        if error:
            detail["error"] = error
        async with self.db.connection() as conn:
            await conn.execute(
                "UPDATE changes SET status = ?, occurred_at = ?, sort_at = ?, detail = ? WHERE id = ?",
                (status, occurred, occurred, json.dumps(detail), change["id"]),
            )
        done = await self.get_change(change["id"])
        self.log_change(done, f"{done['summary']} {status}", level="INFO" if status == "completed" else "ERROR")
        if status == "completed":
            self.ctx.spawn(self._push(done))
        return done

    def _view(self, row: dict) -> dict:
        view = {
            "id": row["id"],
            "service": row["service"],
            "kind": row["kind"],
            "summary": row["summary"],
            "version_from": row["version_from"],
            "version_to": row["version_to"],
            "author": row["author"],
            "started_at": row["started_at"],
            "occurred_at": row["occurred_at"],
            "status": row["status"],
            "ref_url": f"{self.cfg.public_url.rstrip('/')}/changes/{row['id']}",
        }
        if row["notes"]:
            view["notes"] = row["notes"]
        detail = json.loads(row["detail"] or "{}")
        if detail:
            view["detail"] = detail
        return view

    async def get_change(self, change_id: str) -> dict:
        async with self.db.connection() as conn:
            row = await conn.fetchone("SELECT * FROM changes WHERE id = ?", (change_id,))
        if row is None:
            raise ApiError(404, "change_not_found", "change not found")
        return self._view(row)

    async def list_changes(self, *, since: str | None, until: str | None, service: str | None, kind: str | None,
                           limit: int, cursor: str | None) -> dict:
        where, params = [], []
        if since:
            where.append("sort_at >= ?")
            params.append(since)
        if until:
            where.append("sort_at <= ?")
            params.append(until)
        if service:
            where.append("service = ?")
            params.append(service)
        if kind:
            where.append("kind = ?")
            params.append(kind)
        if cursor:
            at, _, seq = cursor.partition("|")
            where.append("(sort_at, seq) > (?, ?)")
            params += [at, int(seq or 0)]
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        async with self.db.connection() as conn:
            rows = await conn.fetchall(f"SELECT * FROM changes {clause} ORDER BY sort_at, seq LIMIT ?", params + [limit + 1])
        more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = f"{rows[-1]['sort_at']}|{rows[-1]['seq']}" if more and rows else None
        return {"changes": [self._view(r) for r in rows], "next_cursor": next_cursor}

    async def audit(self, actor: str | None, action: str, service: str | None, detail: dict) -> None:
        async with self.db.connection() as conn:
            await conn.execute(
                "INSERT INTO audit (at, actor, action, service, detail) VALUES (?,?,?,?,?)",
                (iso_s(), actor, action, service, json.dumps(detail)),
            )

    async def audit_log(self, limit: int = 100) -> list[dict]:
        async with self.db.connection() as conn:
            return await conn.fetchall("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))

    # -- logging and push

    def log_change(self, change: dict, message: str, *, host: str | None = None, level: str = "INFO") -> None:
        event_kind = "deploy" if change["kind"] in ("deploy", "rollback") else "config"
        self.ctx.log.emit(
            level, message, logger="shopsphere.ops", kind=event_kind, service=change["service"], host=host,
            version=change.get("version_to"),
            attrs={
                key: value
                for key, value in {
                    "change.id": change["id"],
                    "change.kind": change["kind"],
                    "change.status": change["status"],
                    "change.author": change.get("author"),
                }.items()
                if value is not None
            },
        )

    async def _push(self, change: dict) -> None:
        if not self.cfg.webhook_urls:
            return
        delivery = new_id("dlv", 12)
        body = json.dumps(
            {"version": "shopsphere-ops.v1", "event": "change.completed", "delivery_id": delivery, "sent_at": iso_s(), "change": change},
            separators=(",", ":"),
        )
        headers = {"Content-Type": "application/json", "X-ShopSphere-Delivery": delivery}
        if self.cfg.webhook_secret:
            digest = hmac.new(self.cfg.webhook_secret.encode(), body.encode(), hashlib.sha256).hexdigest()
            headers["X-ShopSphere-Signature"] = f"sha256={digest}"
        for url in self.cfg.webhook_urls:
            for attempt in range(3):
                try:
                    resp = await self.ctx.http().post(url, content=body, headers=headers, timeout=3.0)
                    if resp.status_code < 300:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(2**attempt)
            else:
                self.ctx.log.warn(f"Change webhook to {url} failed for {change['id']}", logger="shopsphere.ops")

    # -- deploys and rollbacks

    def load_profile(self, service: str, version: str) -> dict | None:
        path = self.cfg.fault_profiles_dir / f"{service}-{version}.yaml"
        if not path.exists():
            return None
        return yaml.safe_load(path.read_text())

    async def release(self, service: str, version: str, *, kind: str = "deploy", author: str | None = None,
                      notes: str | None = None, wait: bool = False) -> dict:
        if self.entry(service).virtual:
            raise ApiError(400, "not_deployable", f"{service} is a virtual dependency")
        targets = self.targets(service)
        before = await self.running_version(service)
        if before == version:
            raise ApiError(409, "already_running", f"{service} already runs {version}")
        verb = "Deploy" if kind == "deploy" else "Rollback"
        change = await self._create_change(
            service, kind, f"{verb} {service} {before} -> {version}", version_from=before, version_to=version,
            author=author, notes=notes,
        )
        self.log_change(change, f"{change['summary']} started")
        task = self.ctx.spawn(self._roll_out(change, targets, version))
        if wait:
            await task
        return await self.get_change(change["id"])

    async def _roll_out(self, change: dict, targets: list[Instance], version: str) -> None:
        step = self.cfg.deploy_step_seconds / self.cfg.time_scale
        try:
            for index, inst in enumerate(targets):
                if index:
                    await asyncio.sleep(step)
                await self.admin(inst, "POST", "/admin/version", {"version": version, "change_id": change["id"]})
                await self._apply_profile(change["service"], version, inst)
                self.log_change(change, f"{change['service']} {version} rolled out to {inst.id}", host=inst.id)
            await self._finish_change(change, "completed")
        except Exception as exc:  # noqa: BLE001 - any failure must close the change record
            await self._finish_change(change, "failed", error=f"{type(exc).__name__}: {exc}")

    async def _apply_profile(self, service: str, version: str, inst: Instance) -> None:
        """A fault profile follows the version: it is cleared on every version change and re-applied when one exists."""
        async with self._profile_lock:
            try:
                await self.admin(inst, "DELETE", "/admin/faults", params={"source": "profile"})
            except AdminCallError:
                return
            await self._install_profile(service, version, inst)

    async def _install_profile(self, service: str, version: str, inst: Instance) -> None:
        profile = self.load_profile(service, version)
        if not profile:
            return
        for fault in profile.get("faults", []):
            try:
                await self.admin(
                    inst, "POST", "/admin/faults",
                    {"type": fault["type"], "params": fault.get("params", {}), "duration_s": parse_duration(fault.get("duration")),
                     "source": f"profile:{profile['name']}"},
                )
            except AdminCallError as exc:
                await self.audit("system", "profile.skipped", service, {"profile": profile["name"], "instance": inst.id, "reason": str(exc)})
                return
        await self.audit("system", "profile.applied", service, {"profile": profile["name"], "version": version, "instance": inst.id})

    async def reconcile_profiles(self) -> None:
        """A restarted instance keeps its version but loses in-memory faults; a bug shipped in a version must survive that."""
        async with self._profile_lock:
            for entry in self.ctx.catalog.entries():
                if entry.virtual or entry.name == self.ctx.settings.service:
                    continue
                for inst in entry.instances:
                    try:
                        state = await self.admin(inst, "GET", "/admin/state")
                        if not state.get("chaos_enabled") or not self.load_profile(entry.name, state["version"]):
                            continue
                        faults = (await self.admin(inst, "GET", "/admin/faults"))["faults"]
                    except AdminCallError:
                        continue
                    if not any(str(f.get("source", "")).startswith("profile:") for f in faults):
                        await self._install_profile(entry.name, state["version"], inst)

    # -- config, flags, migrations

    async def config_change(self, service: str, key: str, value: Any, *, author: str | None = None, notes: str | None = None) -> dict:
        targets = self.targets(service)
        try:
            state = await self.admin(targets[0], "GET", "/admin/state")
        except AdminCallError as exc:
            raise ApiError(502, "instance_unreachable", str(exc)) from exc
        if key not in state["config"]:
            raise ApiError(404, "unknown_config_key", f"{service} has no config key {key}")
        change = await self._create_change(service, "config", f"Config {service} {key}: {state['config'][key]} -> {value}", author=author, notes=notes,
                                           detail={"key": key, "old": state["config"][key], "new": value})
        try:
            for inst in targets:
                await self.admin(inst, "POST", "/admin/config", {"key": key, "value": value, "change_id": change["id"]})
        except AdminCallError as exc:
            return await self._finish_change(change, "failed", error=str(exc))
        return await self._finish_change(change, "completed")

    async def flag_change(self, service: str, flag: str, value: Any, *, author: str | None = None, notes: str | None = None) -> dict:
        targets = self.targets(service)
        try:
            state = await self.admin(targets[0], "GET", "/admin/state")
        except AdminCallError as exc:
            raise ApiError(502, "instance_unreachable", str(exc)) from exc
        if flag not in state["flags"]:
            raise ApiError(404, "unknown_flag", f"{service} has no flag {flag}")
        change = await self._create_change(service, "feature_flag", f"Flag {flag}: {state['flags'][flag]} -> {value} on {service}", author=author, notes=notes,
                                           detail={"flag": flag, "old": state["flags"][flag], "new": value})
        try:
            for inst in targets:
                await self.admin(inst, "POST", "/admin/flags", {"flag": flag, "value": value, "change_id": change["id"]})
        except AdminCallError as exc:
            return await self._finish_change(change, "failed", error=str(exc))
        return await self._finish_change(change, "completed")

    async def migration(self, service: str, name: str, *, duration_s: float = 60.0, author: str | None = None, notes: str | None = None) -> dict:
        targets = self.targets(service)
        change = await self._create_change(service, "migration", f"Migration {name} on {service}", author=author, notes=notes,
                                           detail={"name": name, "duration_s": duration_s})
        self.log_change(change, f"{change['summary']} started")
        try:
            for inst in targets:
                await self.admin(inst, "POST", "/admin/migrations", {"name": name, "duration_s": duration_s, "change_id": change["id"]})
        except AdminCallError as exc:
            return await self._finish_change(change, "failed", error=str(exc))

        async def complete() -> None:
            await asyncio.sleep(duration_s)
            await self._finish_change(change, "completed")

        self.ctx.spawn(complete())
        return change

    # -- faults (private: audited here, never logged to humio or exposed in the change feed)

    async def add_fault(self, service: str, type: str, params: dict | None, duration_s: float | None, *, instance: str | None = None,
                        source: str = "manual", fault_id: str | None = None, actor: str | None = None) -> dict:
        entry = self.entry(service)
        targets = self.targets(service, instance)
        params = dict(params or {})
        if entry.virtual and "route" not in params and entry.instances[0].path_prefix:
            params["route"] = entry.instances[0].path_prefix + "/*"
        fault_id = fault_id or new_id("flt")
        applied = []
        for inst in targets:
            try:
                await self.admin(inst, "POST", "/admin/faults", {"id": fault_id, "type": type, "params": params, "duration_s": duration_s, "source": source})
            except AdminCallError as exc:
                if exc.status == 403:
                    raise ApiError(403, "chaos_disabled", "fault injection is disabled (SHOPSPHERE_CHAOS_ENABLED)") from exc
                raise ApiError(502, "instance_rejected", str(exc)) from exc
            applied.append(inst.id)
        await self.audit(actor, "fault.add", service, {"id": fault_id, "type": type, "params": params, "duration_s": duration_s, "instances": applied})
        return {"id": fault_id, "service": service, "type": type, "instances": applied}

    async def remove_fault(self, fault_id: str, actor: str | None = None) -> dict:
        removed = []
        for entry in self.ctx.catalog.entries():
            if entry.virtual:
                continue
            for inst in entry.instances:
                try:
                    result = await self.admin(inst, "DELETE", f"/admin/faults/{fault_id}")
                except AdminCallError:
                    continue
                if result.get("removed"):
                    removed.append(inst.id)
        await self.audit(actor, "fault.remove", None, {"id": fault_id, "instances": removed})
        return {"id": fault_id, "removed_from": removed}

    async def list_faults(self, service: str | None = None) -> list[dict]:
        names = [service] if service else [e.name for e in self.ctx.catalog.entries() if not e.virtual]
        out = []
        for name in names:
            for inst in self.targets(name):
                try:
                    data = await self.admin(inst, "GET", "/admin/faults")
                except AdminCallError:
                    continue
                out += [{**f, "instance": inst.id, "service": name} for f in data["faults"]]
        return out

    async def clear_faults(self, source_prefix: str) -> int:
        removed = 0
        for entry in self.ctx.catalog.entries():
            if entry.virtual:
                continue
            for inst in entry.instances:
                try:
                    removed += (await self.admin(inst, "DELETE", "/admin/faults", params={"source": source_prefix}))["removed"]
                except AdminCallError:
                    continue
        await self.audit("system", "fault.clear", None, {"source": source_prefix, "removed": removed})
        return removed

    async def previous_version(self, service: str) -> str:
        """The version that was running before the latest completed deploy of the service."""
        async with self.db.connection() as conn:
            row = await conn.fetchone(
                "SELECT version_from FROM changes WHERE service = ? AND kind = 'deploy' AND status = 'completed' ORDER BY seq DESC LIMIT 1",
                (service,),
            )
        if row is None or not row["version_from"]:
            raise ApiError(409, "no_previous_version", f"no earlier version of {service} is known")
        return row["version_from"]

    async def find_flag_service(self, flag: str) -> str:
        guess = f"{flag.split('.')[0]}-service"
        candidates = [guess] if any(e.name == guess for e in self.ctx.catalog.entries()) else []
        candidates += [e.name for e in self.ctx.catalog.entries() if not e.virtual and e.name != guess and e.name != "shopsphere-ops"]
        for name in candidates:
            try:
                state = await self.admin(self.targets(name)[0], "GET", "/admin/state")
            except (AdminCallError, ApiError):
                continue
            if flag in state["flags"]:
                return name
        raise ApiError(404, "unknown_flag", f"no service has flag {flag}")

    def log_run(self, run: Any, message: str) -> None:
        # DEBUG is never shipped or printed, so scenario activity stays out of the log store.
        self.ctx.log.debug(message, logger="shopsphere.ops.scenarios", attrs={"scenario.run": run.id})

    # -- traffic

    async def get_traffic(self) -> dict:
        async with self.db.connection() as conn:
            row = await conn.fetchone("SELECT value FROM kv WHERE key = 'traffic'")
        base = {"enabled": True, "rps": self.cfg.traffic_rps, "multiplier": 1.0}
        return {**base, **(json.loads(row["value"]) if row else {})}

    async def set_traffic(self, *, rps: float | None = None, multiplier: float | None = None, enabled: bool | None = None) -> dict:
        current = await self.get_traffic()
        for key, value in (("rps", rps), ("multiplier", multiplier), ("enabled", enabled)):
            if value is not None:
                current[key] = value
        current["updated_at"] = iso_s()
        async with self.db.connection() as conn:
            await conn.execute("INSERT INTO kv (key, value) VALUES ('traffic', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (json.dumps(current),))
        return current
