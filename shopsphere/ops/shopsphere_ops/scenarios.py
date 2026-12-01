"""Scenario runner: replays timed steps against the control plane, Jira and Beacon."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import yaml

from shopsphere_common.app import ServiceContext
from shopsphere_common.db import Database
from shopsphere_common.errors import ApiError
from shopsphere_common.ids import iso_s, new_id

from .config import OpsConfig
from .control import AdminCallError, Control, parse_duration

ACTIONS = {
    "deploy", "rollback", "config", "flag", "migration", "fault.add", "fault.remove",
    "jira.create", "jira.comment", "jira.transition", "beacon.ack", "beacon.silence",
    "traffic.set", "wait", "pause",
}
FAIL_SOFT_PREFIXES = ("jira.", "beacon.")


class _SafeDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


class Run:
    def __init__(self, run_id: str, name: str, spec: dict):
        self.id = run_id
        self.name = name
        self.status = "running"
        self.started_at = iso_s()
        self.finished_at: str | None = None
        self.refs: dict[str, Any] = {}
        self.steps: list[dict] = []
        self.task: asyncio.Task | None = None
        self.resume = asyncio.Event()
        self.spec = spec

    def view(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "steps": self.steps,
        }


class ScenarioRunner:
    def __init__(self, ctx: ServiceContext, db: Database, cfg: OpsConfig, control: Control):
        self.ctx = ctx
        self.db = db
        self.cfg = cfg
        self.control = control
        self.runs: dict[str, Run] = {}

    # -- catalog

    def _load_file(self, path: Path) -> dict:
        spec = yaml.safe_load(path.read_text()) or {}
        spec.setdefault("name", path.stem)
        return spec

    def load(self, name: str) -> dict:
        path = self.cfg.scenarios_dir / f"{name}.yaml"
        if not path.exists() or "/" in name or ".." in name:
            raise ApiError(404, "scenario_not_found", f"unknown scenario {name}")
        return self._load_file(path)

    def list(self) -> list[dict]:
        out = []
        for path in sorted(self.cfg.scenarios_dir.glob("*.yaml")):
            spec = self._load_file(path)
            out.append(self.public(spec))
        return out

    @staticmethod
    def public(spec: dict) -> dict:
        """The `expect` block is for test harnesses and is never returned by the API."""
        return {
            "name": spec["name"],
            "description": spec.get("description", ""),
            "duration": spec.get("duration"),
            "steps": [{"at": s.get("at", "0s"), "action": s["action"]} for s in spec.get("steps", [])],
        }

    # -- runs

    async def start(self, name: str, *, wait: bool = False) -> dict:
        spec = self.load(name)
        for step in spec.get("steps", []):
            if step.get("action") not in ACTIONS:
                raise ApiError(400, "invalid_scenario", f"unknown action {step.get('action')!r} in {name}")
        run = Run(new_id("run", 8), name, spec)
        self.runs[run.id] = run
        await self._save(run)
        run.task = self.ctx.spawn(self._execute(run))
        if wait:
            await run.task
        return run.view()

    async def get(self, run_id: str) -> dict:
        run = self.runs.get(run_id)
        if run:
            return run.view()
        async with self.db.connection() as conn:
            row = await conn.fetchone("SELECT state FROM scenario_runs WHERE id = ?", (run_id,))
        if row is None:
            raise ApiError(404, "run_not_found", "scenario run not found")
        return json.loads(row["state"])

    async def list_runs(self) -> list[dict]:
        async with self.db.connection() as conn:
            rows = await conn.fetchall("SELECT state FROM scenario_runs ORDER BY started_at DESC LIMIT 50")
        live = {r.id: r.view() for r in self.runs.values()}
        return [live.get(json.loads(r["state"])["id"], json.loads(r["state"])) for r in rows]

    async def stop(self, run_id: str) -> dict:
        run = self.runs.get(run_id)
        if run is None:
            return await self.get(run_id)
        if run.status in ("running", "paused"):
            run.status = "stopped"
            if run.task:
                run.task.cancel()
            await self.control.clear_faults(f"scenario:{run.id}")
            run.finished_at = iso_s()
            for step in run.steps:
                if step["status"] in ("pending", "running"):
                    step["status"] = "cancelled"
            await self._save(run)
        return run.view()

    async def resume(self, run_id: str) -> dict:
        run = self.runs.get(run_id)
        if run is None:
            raise ApiError(404, "run_not_found", "scenario run not found")
        if run.status != "paused":
            raise ApiError(409, "not_paused", "scenario run is not paused")
        run.resume.set()
        return run.view()

    async def _save(self, run: Run) -> None:
        async with self.db.connection() as conn:
            await conn.execute(
                "INSERT INTO scenario_runs (id, name, status, started_at, finished_at, state) VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET status = excluded.status, finished_at = excluded.finished_at, state = excluded.state",
                (run.id, run.name, run.status, run.started_at, run.finished_at, json.dumps(run.view())),
            )

    # -- execution

    def _timeline(self, spec: dict) -> list[dict]:
        events = []
        for index, step in enumerate(spec.get("steps", [])):
            offset = parse_duration(step.get("at"), 0.0)
            count = int(step.get("count", 1)) if step["action"] == "jira.create" else 1
            spread = parse_duration(step.get("spread"), 0.0) or 0.0
            for n in range(count):
                events.append(
                    {"index": index, "n": n + 1, "count": count, "at": offset + (spread * n / count if count > 1 else 0.0), "step": step}
                )
        events.sort(key=lambda e: (e["at"], e["index"], e["n"]))
        return events

    async def _execute(self, run: Run) -> None:
        scale = self.cfg.time_scale
        events = self._timeline(run.spec)
        run.steps = [
            {"index": i, "at": e["at"], "action": e["step"]["action"], "n": e["n"], "status": "pending"} for i, e in enumerate(events)
        ]
        await self._save(run)
        self.control.log_run(run, "Scenario run started")
        started = time.monotonic()
        shift = 0.0
        failed = False
        try:
            for i, event in enumerate(events):
                target = started + event["at"] / scale + shift
                await asyncio.sleep(max(0.0, target - time.monotonic()))
                record = run.steps[i]
                record["status"] = "running"
                action = event["step"]["action"]
                if action == "pause":
                    run.status = "paused"
                    run.resume.clear()
                    await self._save(run)
                    paused_at = time.monotonic()
                    await run.resume.wait()
                    shift += time.monotonic() - paused_at
                    run.status = "running"
                    record["status"] = "done"
                    await self._save(run)
                    continue
                if action == "wait":
                    seconds = (parse_duration(event["step"].get("duration"), 0.0) or 0.0) / scale
                    await asyncio.sleep(seconds)
                    shift += seconds
                    record["status"] = "done"
                    continue
                try:
                    detail = await self._act(run, action, event)
                    record["status"] = "done"
                    if detail:
                        record["detail"] = detail
                except (ApiError, AdminCallError, httpx.HTTPError, KeyError, ValueError) as exc:
                    message = exc.message if isinstance(exc, ApiError) else f"{type(exc).__name__}: {exc}"
                    if action.startswith(FAIL_SOFT_PREFIXES):
                        record["status"] = "skipped"
                    else:
                        record["status"] = "failed"
                        failed = True
                    record["detail"] = {"error": message}
                await self._save(run)
            total = parse_duration(run.spec.get("duration"), 0.0) or 0.0
            await asyncio.sleep(max(0.0, started + total / scale + shift - time.monotonic()))
            run.status = "completed_with_errors" if failed else "completed"
        except asyncio.CancelledError:
            run.status = "stopped"
            raise
        finally:
            run.finished_at = iso_s()
            await self._save(run)
            self.control.log_run(run, f"Scenario run {run.status}")

    async def _act(self, run: Run, action: str, event: dict) -> dict | None:
        step = event["step"]
        scale = self.cfg.time_scale
        ctl = self.control
        actor = f"scenario:{run.name}"
        if action in ("deploy", "rollback"):
            service = step["service"]
            if action == "deploy":
                change = await ctl.release(service, str(step["version"]), kind="deploy", author=step.get("author"), notes=step.get("notes"))
            else:
                version = step.get("to_version") or await ctl.previous_version(service)
                change = await ctl.release(service, str(version), kind="rollback", author=step.get("author"), notes=step.get("notes"))
            run.refs[step.get("as", f"step{event['index']}")] = change["id"]
            return {"change": change["id"]}
        if action == "config":
            change = await ctl.config_change(step["service"], step["key"], step["value"], author=step.get("author"), notes=step.get("notes"))
            run.refs[step.get("as", f"step{event['index']}")] = change["id"]
            return {"change": change["id"], "status": change["status"]}
        if action == "flag":
            service = step.get("service") or await ctl.find_flag_service(step["flag"])
            change = await ctl.flag_change(service, step["flag"], step["value"], author=step.get("author"), notes=step.get("notes"))
            run.refs[step.get("as", f"step{event['index']}")] = change["id"]
            return {"change": change["id"], "status": change["status"]}
        if action == "migration":
            seconds = (parse_duration(step.get("duration"), 60.0) or 60.0) / scale
            change = await ctl.migration(step["service"], step["name"], duration_s=seconds, author=step.get("author"), notes=step.get("notes"))
            run.refs[step.get("as", f"step{event['index']}")] = change["id"]
            return {"change": change["id"]}
        if action == "fault.add":
            duration = parse_duration(step.get("duration"), 900.0)
            result = await ctl.add_fault(
                step["service"], step["type"], step.get("params"), duration / scale if duration else None,
                instance=step.get("instance"), source=f"scenario:{run.id}", actor=actor,
            )
            run.refs[step.get("as", f"fault{event['index']}")] = result["id"]
            return {"fault": result["id"]}
        if action == "fault.remove":
            ref = step.get("ref") or step.get("id")
            fault_id = run.refs.get(ref, ref)
            result = await ctl.remove_fault(str(fault_id), actor=actor)
            return {"removed_from": result["removed_from"]}
        if action == "traffic.set":
            current = await ctl.set_traffic(rps=step.get("rps"), multiplier=step.get("multiplier"), enabled=step.get("enabled"))
            return {"traffic": current}
        if action == "jira.create":
            return await self._jira_create(run, event)
        if action == "jira.comment":
            key = run.refs.get(step["issue"], step["issue"])
            await self._jira("POST", f"/rest/api/2/issue/{key}/comment", {"body": step["body"]})
            return {"issue": key}
        if action == "jira.transition":
            return await self._jira_transition(run, step)
        if action == "beacon.ack":
            return await self._beacon_ack(step)
        if action == "beacon.silence":
            return await self._beacon_silence(step)
        raise ApiError(400, "unknown_action", action)

    # -- Jira and Beacon (best effort: a missing support app must not break the scenario)

    async def _jira(self, method: str, path: str, body: dict | None = None) -> Any:
        headers = {"Authorization": f"Bearer {self.cfg.jira_token}"} if self.cfg.jira_token else {}
        resp = await self.ctx.http().request(method, self.cfg.jira_url.rstrip("/") + path, json=body, headers=headers, timeout=5.0)
        if resp.status_code >= 400:
            raise ApiError(502, "jira_error", f"Jira answered HTTP {resp.status_code}: {resp.text[:200]}")
        return resp.json() if resp.content else {}

    def _template(self, name: str) -> dict:
        path = self.cfg.scenarios_dir / "templates" / f"{name}.yaml"
        if ".." not in name and not name.startswith("/") and path.exists():
            return yaml.safe_load(path.read_text()) or {}
        raise ApiError(404, "template_not_found", f"unknown Jira template {name}")

    async def _jira_create(self, run: Run, event: dict) -> dict:
        step = event["step"]
        fields = self._template(step["template"]) if step.get("template") else {}
        fields = {**fields, **{k: v for k, v in step.items() if k in ("project", "issuetype", "summary", "description", "priority", "component", "labels")}}
        subs = _SafeDict(n=event["n"], count=event["count"], run=run.id)
        summary = str(fields.get("summary", "Support request")).format_map(subs)
        body = {
            "fields": {
                "project": {"key": fields.get("project", "SUP")},
                "issuetype": {"name": fields.get("issuetype", "Task")},
                "summary": summary,
                "description": str(fields.get("description", "")).format_map(subs),
                "priority": {"name": fields.get("priority", "Major")},
                "components": [{"name": fields["component"]}] if fields.get("component") else [],
                "labels": list(fields.get("labels", [])),
            }
        }
        created = await self._jira("POST", "/rest/api/2/issue", body)
        run.refs[step.get("as", f"issue{event['index']}") + (f"-{event['n']}" if event["count"] > 1 else "")] = created["key"]
        return {"issue": created["key"]}

    async def _jira_transition(self, run: Run, step: dict) -> dict:
        key = run.refs.get(step["issue"], step["issue"])
        wanted = str(step["to"]).lower()
        options = (await self._jira("GET", f"/rest/api/2/issue/{key}/transitions")).get("transitions", [])
        match = next(
            (t for t in options if str(t.get("id")) == wanted or str(t.get("name", "")).lower() == wanted or str(t.get("to", {}).get("name", "")).lower() == wanted),
            None,
        )
        if match is None:
            raise ApiError(409, "transition_unavailable", f"{key} cannot move to {step['to']}")
        await self._jira("POST", f"/rest/api/2/issue/{key}/transitions", {"transition": {"id": match["id"]}})
        return {"issue": key, "to": match.get("name", step["to"])}

    async def _beacon(self, method: str, path: str, body: dict | None = None, params: dict | None = None) -> Any:
        headers = {"Authorization": f"Bearer {self.cfg.beacon_token}"} if self.cfg.beacon_token else {}
        resp = await self.ctx.http().request(method, self.cfg.beacon_url.rstrip("/") + path, json=body, params=params, headers=headers, timeout=5.0)
        if resp.status_code >= 400:
            raise ApiError(502, "beacon_error", f"Beacon answered HTTP {resp.status_code}: {resp.text[:200]}")
        return resp.json() if resp.content else {}

    @staticmethod
    def _matches(alert: dict, match: dict) -> bool:
        labels = {**alert, **(alert.get("labels") or {})}
        return all(str(labels.get(k)) == str(v) for k, v in match.items())

    async def _beacon_ack(self, step: dict) -> dict:
        data = await self._beacon("GET", "/api/v1/alerts", params={"status": "firing", "limit": 200})
        alerts = data.get("alerts", data) if isinstance(data, dict) else data
        acked = []
        for alert in alerts:
            if not self._matches(alert, step.get("match", {})):
                continue
            alert_id = alert.get("id") or alert.get("alert_id")
            await self._beacon("POST", f"/api/v1/alerts/{alert_id}/ack", {"actor": step.get("actor", "oncall"), "comment": step.get("comment", "Acknowledged")})
            acked.append(alert_id)
        return {"acked": acked}

    async def _beacon_silence(self, step: dict) -> dict:
        seconds = (parse_duration(step.get("duration"), 1800.0) or 1800.0) / self.cfg.time_scale
        created = await self._beacon(
            "POST", "/api/v1/silences",
            {"matchers": step.get("match", {}), "duration_s": seconds, "created_by": step.get("actor", "oncall"), "comment": step.get("comment", "Maintenance window")},
        )
        return {"silence": created.get("id")}
