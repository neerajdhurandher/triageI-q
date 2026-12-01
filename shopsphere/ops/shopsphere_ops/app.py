"""shopsphere-ops: deploys, config changes, change feed, faults, scenarios and traffic control."""

from __future__ import annotations

import asyncio
import html
from pathlib import Path
from typing import Any

from fastapi import Depends
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from shopsphere_common.app import create_service_app
from shopsphere_common.auth import admin_guard
from shopsphere_common.errors import ApiError
from shopsphere_common.settings import Settings

from .config import OpsConfig
from .control import CHANGE_KINDS, SCHEMA, Control, parse_duration
from .scenarios import ScenarioRunner

STATIC = Path(__file__).parent / "static"
MAX_FAULT_SECONDS = 2 * 3600
RECONCILE_INTERVAL_S = 15.0


class DeployBody(BaseModel):
    service: str
    version: str
    author: str | None = None
    notes: str | None = None


class RollbackBody(BaseModel):
    service: str
    to_version: str
    author: str | None = None
    notes: str | None = None


class ConfigBody(BaseModel):
    service: str
    key: str
    value: Any
    author: str | None = None
    notes: str | None = None


class FlagBody(BaseModel):
    flag: str
    value: Any
    service: str | None = None
    author: str | None = None
    notes: str | None = None


class MigrationBody(BaseModel):
    service: str
    name: str
    duration: str | float = Field(default=60, description="seconds or a string such as 90s or 2m")
    author: str | None = None
    notes: str | None = None


class FaultBody(BaseModel):
    service: str
    type: str
    params: dict = Field(default_factory=dict)
    duration: str | float = "15m"
    instance: str | None = None


class TrafficBody(BaseModel):
    rps: float | None = Field(default=None, ge=0, le=500)
    multiplier: float | None = Field(default=None, ge=0, le=50)
    enabled: bool | None = None


def create_app(settings: Settings | None = None, ops_config: OpsConfig | None = None):
    settings = settings or Settings.from_env("shopsphere-ops")
    cfg = ops_config or OpsConfig.from_env()
    app = create_service_app(settings, title="ShopSphere Ops")
    ctx = app.state.ctx
    db = ctx.add_db("ops", shared=False)
    control = Control(ctx, db, cfg)
    runner = ScenarioRunner(ctx, db, cfg, control)
    app.state.control = control
    app.state.runner = runner
    admin = Depends(admin_guard(settings.admin_token))

    @ctx.on_startup
    async def init() -> None:
        await db.init_schema(SCHEMA)
        ctx.spawn(reconcile_loop())

    async def reconcile_loop() -> None:
        while True:
            await asyncio.sleep(RECONCILE_INTERVAL_S)
            try:
                await control.reconcile_profiles()
            except Exception as exc:  # noqa: BLE001
                ctx.log.warn(f"Profile reconcile failed: {exc}", logger="shopsphere.ops")

    # -- changes

    @app.post("/api/deploys", status_code=202, dependencies=[admin])
    async def deploy(body: DeployBody, wait: bool = False):
        await control.audit(body.author, "deploy", body.service, body.model_dump())
        return await control.release(body.service, body.version, kind="deploy", author=body.author, notes=body.notes, wait=wait)

    @app.post("/api/rollbacks", status_code=202, dependencies=[admin])
    async def rollback(body: RollbackBody, wait: bool = False):
        await control.audit(body.author, "rollback", body.service, body.model_dump())
        return await control.release(body.service, body.to_version, kind="rollback", author=body.author, notes=body.notes, wait=wait)

    @app.post("/api/config-changes", status_code=201, dependencies=[admin])
    async def config_change(body: ConfigBody):
        await control.audit(body.author, "config", body.service, body.model_dump())
        return await control.config_change(body.service, body.key, body.value, author=body.author, notes=body.notes)

    @app.post("/api/flags", status_code=201, dependencies=[admin])
    async def flag_change(body: FlagBody):
        service = body.service or await control.find_flag_service(body.flag)
        await control.audit(body.author, "flag", service, body.model_dump())
        return await control.flag_change(service, body.flag, body.value, author=body.author, notes=body.notes)

    @app.post("/api/migrations", status_code=202, dependencies=[admin])
    async def migration(body: MigrationBody):
        await control.audit(body.author, "migration", body.service, body.model_dump())
        seconds = parse_duration(body.duration, 60.0) or 60.0
        return await control.migration(body.service, body.name, duration_s=seconds, author=body.author, notes=body.notes)

    @app.get("/api/changes")
    async def changes(since: str | None = None, until: str | None = None, service: str | None = None, kind: str | None = None,
                      limit: int = 100, cursor: str | None = None):
        if kind and kind not in CHANGE_KINDS:
            raise ApiError(400, "invalid_kind", f"kind must be one of {', '.join(CHANGE_KINDS)}")
        return await control.list_changes(since=since, until=until, service=service, kind=kind, limit=max(1, min(limit, 500)), cursor=cursor)

    @app.get("/api/changes/{change_id}")
    async def change(change_id: str):
        return await control.get_change(change_id)

    @app.get("/changes/{change_id}", response_class=HTMLResponse)
    async def change_page(change_id: str):
        item = await control.get_change(change_id)
        rows = "".join(f"<tr><th>{html.escape(str(k))}</th><td>{html.escape(str(v))}</td></tr>" for k, v in item.items() if v is not None)
        return HTMLResponse(
            f"<!doctype html><title>{html.escape(change_id)}</title>"
            "<style>body{font:14px system-ui;margin:2rem}th{text-align:left;padding-right:1rem}</style>"
            f"<h1>{html.escape(change_id)}</h1><table>{rows}</table>"
        )

    # -- faults (private)

    @app.post("/api/faults", status_code=201, dependencies=[admin])
    async def add_fault(body: FaultBody):
        seconds = parse_duration(body.duration, 900.0) or 900.0
        if seconds <= 0 or seconds > MAX_FAULT_SECONDS:
            raise ApiError(400, "invalid_duration", f"duration must be between 1s and {MAX_FAULT_SECONDS // 3600}h")
        return await control.add_fault(body.service, body.type, body.params, seconds, instance=body.instance, actor="api")

    @app.get("/api/faults", dependencies=[admin])
    async def list_faults(service: str | None = None):
        return {"faults": await control.list_faults(service)}

    @app.delete("/api/faults/{fault_id}", dependencies=[admin])
    async def remove_fault(fault_id: str):
        return await control.remove_fault(fault_id, actor="api")

    @app.get("/api/audit", dependencies=[admin])
    async def audit(limit: int = 100):
        return {"audit": await control.audit_log(max(1, min(limit, 500)))}

    # -- scenarios

    @app.get("/api/scenarios")
    async def scenarios():
        return {"scenarios": runner.list()}

    @app.post("/api/scenarios/{name}/run", status_code=202, dependencies=[admin])
    async def run_scenario(name: str, wait: bool = False):
        await control.audit("api", "scenario.run", None, {"name": name})
        return await runner.start(name, wait=wait)

    @app.get("/api/scenario-runs")
    async def scenario_runs():
        return {"runs": await runner.list_runs()}

    @app.get("/api/scenario-runs/{run_id}")
    async def scenario_run(run_id: str):
        return await runner.get(run_id)

    @app.post("/api/scenario-runs/{run_id}/stop", dependencies=[admin])
    async def stop_run(run_id: str):
        return await runner.stop(run_id)

    @app.post("/api/scenario-runs/{run_id}/resume", dependencies=[admin])
    async def resume_run(run_id: str):
        return await runner.resume(run_id)

    # -- traffic

    @app.get("/api/traffic")
    async def traffic():
        return await control.get_traffic()

    @app.post("/api/traffic", dependencies=[admin])
    async def set_traffic(body: TrafficBody):
        await control.audit("api", "traffic.set", None, body.model_dump(exclude_none=True))
        return await control.set_traffic(rps=body.rps, multiplier=body.multiplier, enabled=body.enabled)

    # -- overview and UI

    @app.get("/api/services")
    async def services():
        out = []
        for entry in ctx.catalog.entries():
            if entry.virtual:
                continue
            out.append({"service": entry.name, "tier": entry.tier, "version": await control.running_version(entry.name) if entry.name != settings.service else entry.version,
                        "instances": [i.id for i in entry.instances]})
        return {"services": out}

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return HTMLResponse((STATIC / "index.html").read_text())

    return app
