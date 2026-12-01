"""Service factory: wires logging, metrics, tracing, faults, health, version and admin endpoints."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx
from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.routing import Match

from . import tracing
from .auth import admin_guard
from .catalog import ServiceCatalog
from .clients import (
    CircuitBreaker,
    CircuitOpenError,
    DependencyClient,
    DependencyError,
    DependencyTimeoutError,
)
from .db import Database, DatabaseLocked, PoolTimeout
from .errors import ApiError, error_location
from .faults import ChaosDisabled, FaultEngine
from .ids import user_ref
from .logs import LogShipper, ServiceLogger
from .metrics import Metrics, status_class
from .runtime import RuntimeState
from .settings import Settings

Hook = Callable[[], Awaitable[None]]


class ServiceContext:
    def __init__(
        self,
        settings: Settings,
        *,
        config_defaults: dict | None = None,
        flag_defaults: dict | None = None,
        ship_logs: bool = True,
    ):
        self.settings = settings
        self.catalog = ServiceCatalog.load(settings.catalog_path)
        try:
            version = self.catalog.get(settings.service).version
        except KeyError:
            version = "1.0.0"
        state_path = Path(settings.data_dir) / "state" / f"{settings.instance_id}.json"
        self.state = RuntimeState(settings.service, version, config_defaults, flag_defaults, state_path)
        self.faults = FaultEngine(settings.chaos_enabled, seed=settings.sim_seed)
        self.metrics = Metrics()
        self.shipper = LogShipper(settings, settings.service) if ship_logs else None
        self.log = ServiceLogger(settings, settings.service, lambda: self.state.version, self.shipper)
        self.dbs: list[Database] = []
        self.required: list[str] = []
        self.startup_hooks: list[Hook] = []
        self.shutdown_hooks: list[Hook] = []
        self.started_at = time.time()
        self._http: httpx.AsyncClient | None = None
        self._clients: dict[str, DependencyClient] = {}
        self._tasks: list[asyncio.Task] = []
        self._dep_cache: dict[str, tuple[float, bool]] = {}
        self.metrics.set_info(self.state.version, self.state.config_hash)

    # -- configuration helpers

    def cfg(self, key: str, default: Any = None) -> Any:
        return self.state.config.get(key, default)

    def flag(self, name: str, default: Any = None) -> Any:
        return self.state.flags.get(name, default)

    def on_startup(self, fn: Hook) -> Hook:
        self.startup_hooks.append(fn)
        return fn

    def on_shutdown(self, fn: Hook) -> Hook:
        self.shutdown_hooks.append(fn)
        return fn

    def add_db(
        self,
        name: str,
        *,
        pool_size_key: str | None = None,
        pool_size: int = 10,
        latency_key: str | None = None,
        acquire_timeout_key: str | None = None,
        shared: bool = True,
    ) -> Database:
        """Opens the service database. Instances of one service share a file when `shared` is true."""
        file = f"{self.settings.service}.db" if shared else f"{self.settings.instance_id}.db"
        path = Path(self.settings.data_dir) / self.settings.service / file
        size = int(self.cfg(pool_size_key, pool_size)) if pool_size_key else pool_size
        db = Database(
            path,
            name=name,
            pool_size=size,
            acquire_timeout_s=float(self.cfg(acquire_timeout_key, 1000)) / 1000 if acquire_timeout_key else 1.0,
            latency_fn=(lambda: float(self.cfg(latency_key, 0)) / 1000) if latency_key else None,
            metrics=self.metrics,
            faults=self.faults,
        )
        if pool_size_key:
            self.state.on_change(pool_size_key, db.resize)
        if acquire_timeout_key:
            self.state.on_change(acquire_timeout_key, lambda v: setattr(db, "acquire_timeout_s", float(v) / 1000))
        self.dbs.append(db)
        return db

    def require(self, *dependencies: str) -> None:
        self.required.extend(dependencies)

    # -- outbound

    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(limits=httpx.Limits(max_connections=200, max_keepalive_connections=50))
        return self._http

    def client(
        self,
        dependency: str,
        *,
        timeout_key: str | None = None,
        retries_key: str | None = None,
        default_timeout_ms: int = 2000,
        default_retries: int = 0,
        breaker: CircuitBreaker | None = None,
    ) -> DependencyClient:
        if dependency not in self._clients:
            self._clients[dependency] = DependencyClient(
                dependency=dependency,
                catalog=self.catalog,
                http=self.http,
                config=self.cfg,
                faults=self.faults,
                metrics=self.metrics,
                log=self.log,
                timeout_key=timeout_key,
                retries_key=retries_key,
                default_timeout_ms=default_timeout_ms,
                default_retries=default_retries,
                breaker=breaker,
            )
        return self._clients[dependency]

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.append(task)
        return task

    # -- lifecycle

    async def start(self) -> None:
        if self.shipper is not None:
            await self.shipper.start()
        self.log.info(
            f"{self.settings.service} started", logger="shopsphere.startup", kind="startup", config_hash=self.state.config_hash
        )
        for hook in self.startup_hooks:
            await hook()

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        for hook in self.shutdown_hooks:
            await hook()
        if self._http is not None:
            await self._http.aclose()
        if self.shipper is not None:
            await self.shipper.stop()
        for db in self.dbs:
            db.close()

    # -- readiness

    async def dependency_reachable(self, dependency: str) -> bool:
        cached = self._dep_cache.get(dependency)
        if cached and time.monotonic() - cached[0] < 3.0:
            return cached[1]

        async def probe(url: str) -> bool:
            try:
                resp = await self.http().get(url + "/health/live", timeout=1.0)
                return resp.status_code == 200
            except httpx.HTTPError:
                return False

        results = await asyncio.gather(*(probe(i.url) for i in self.catalog.instances(dependency)))
        ok = any(results)
        self._dep_cache[dependency] = (time.monotonic(), ok)
        return ok


def route_template(app: FastAPI, request: Request) -> str:
    for route in app.router.routes:
        match, _ = route.matches(request.scope)
        if match == Match.FULL:
            return getattr(route, "path", "unmatched")
    return "unmatched"


def _coerce(old: Any, value: Any) -> Any:
    if isinstance(old, bool):
        return value if isinstance(value, bool) else str(value).lower() in ("1", "true", "yes", "on")
    if isinstance(old, int):
        return int(value)
    if isinstance(old, float):
        return float(value)
    return value


def create_service_app(
    settings: Settings,
    *,
    config_defaults: dict | None = None,
    flag_defaults: dict | None = None,
    ship_logs: bool = True,
    title: str | None = None,
) -> FastAPI:
    ctx = ServiceContext(settings, config_defaults=config_defaults, flag_defaults=flag_defaults, ship_logs=ship_logs)

    async def lifespan(app: FastAPI):
        await ctx.start()
        try:
            yield
        finally:
            await ctx.stop()

    app = FastAPI(title=title or settings.service, lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.ctx = ctx
    admin = admin_guard(settings.admin_token)

    # -- exception handlers: every handled error is remembered so the request log carries error.* fields

    def render(request: Request, exc: Exception, status: int, code: str, message: str, headers=None, **extra) -> JSONResponse:
        request.state.error = exc
        return JSONResponse({"error": code, "message": message, **extra}, status_code=status, headers=headers)

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError):
        return render(request, exc, exc.status, exc.code, exc.message, exc.headers, **exc.extra)

    @app.exception_handler(PoolTimeout)
    async def _pool_timeout(request: Request, exc: PoolTimeout):
        return render(request, exc, 503, "db_pool_exhausted", "database connection pool exhausted")

    @app.exception_handler(DatabaseLocked)
    async def _db_locked(request: Request, exc: DatabaseLocked):
        return render(request, exc, 503, "db_locked", "database is locked")

    @app.exception_handler(DependencyTimeoutError)
    async def _dep_timeout(request: Request, exc: DependencyTimeoutError):
        return render(request, exc, 504, "dependency_timeout", f"{exc.dependency} timed out")

    @app.exception_handler(CircuitOpenError)
    async def _dep_open(request: Request, exc: CircuitOpenError):
        return render(request, exc, 503, "dependency_unavailable", f"{exc.dependency} unavailable")

    @app.exception_handler(DependencyError)
    async def _dep_error(request: Request, exc: DependencyError):
        return render(request, exc, 502, "dependency_error", f"{exc.dependency} failed")

    # -- request observability

    @app.middleware("http")
    async def observe(request: Request, call_next):
        path = request.url.path
        if path.startswith("/admin"):
            return await call_next(request)
        route = route_template(app, request)
        probe = path.startswith("/health") or path in ("/metrics", "/version")
        req = tracing.start_request(request.headers.get("traceparent"), request.headers.get("x-request-id"))
        uid = request.headers.get("x-user-id")
        if uid:
            req.user_ref = user_ref(uid)
        started = time.perf_counter()
        error: BaseException | None = None
        response: Response | None = None
        try:
            if not probe:
                override = await ctx.faults.apply_inbound(route, request.method)
                if override is not None:
                    response = JSONResponse(override[1], status_code=override[0])
            if response is None:
                response = await call_next(request)
        except Exception as exc:  # noqa: BLE001 - last line of defence, reported as a 500 with error.* fields
            error = exc
            response = JSONResponse({"error": "internal_error", "message": "internal error"}, status_code=500)
        duration = time.perf_counter() - started
        status = response.status_code
        if error is None:
            error = getattr(request.state, "error", None)
        ctx.metrics.http_requests_total.labels(route=route, method=request.method, status_class=status_class(status)).inc()
        ctx.metrics.http_request_duration_seconds.labels(route=route).observe(duration)
        attrs = {
            "http.method": request.method,
            "http.route": route,
            "http.status_code": status,
            "duration_ms": round(duration * 1000, 1),
        }
        level = "DEBUG" if probe else "ERROR" if status >= 500 else "WARN" if status >= 400 else "INFO"
        kwargs: dict[str, Any] = {}
        if level == "ERROR":
            cause = (getattr(error, "__cause__", None) or error) if error is not None else None
            if cause is not None:
                kwargs["exc"] = cause
            else:
                kwargs.update(
                    error_type=f"HTTP{status}", error_message=f"HTTP {status} on {route}",
                    error_location=f"{settings.service}:{route}",
                )
        ctx.log.emit(level, f"{request.method} {route} -> {status}", logger="shopsphere.http", kind="request", attrs=attrs, **kwargs)
        response.headers["X-Request-ID"] = req.request_id
        response.headers["traceparent"] = f"00-{req.trace_id}-{req.span_id}-01"
        tracing.clear()
        return response

    # -- standard endpoints

    @app.get("/health/live")
    async def live():
        return {"status": "live"}

    @app.get("/health/ready")
    async def ready():
        checks: dict[str, str] = {}
        if await ctx.faults.health_flap():
            return JSONResponse({"status": "not_ready", "checks": {"readiness": "failing"}}, status_code=503)
        for db in ctx.dbs:
            try:
                await db.ping(0.5)
                checks[f"db:{db.name}"] = "ok"
            except Exception as exc:  # noqa: BLE001
                checks[f"db:{db.name}"] = f"error: {type(exc).__name__}"
        for dep in ctx.required:
            checks[f"dependency:{dep}"] = "ok" if await ctx.dependency_reachable(dep) else "unreachable"
        ok = all(v == "ok" for v in checks.values())
        return JSONResponse({"status": "ready" if ok else "not_ready", "checks": checks}, status_code=200 if ok else 503)

    @app.get("/metrics")
    async def metrics():
        memory, disk = ctx.faults.pressure()
        ctx.metrics.refresh(memory, disk)
        return Response(ctx.metrics.render(), media_type=ctx.metrics.content_type)

    @app.get("/version")
    async def version():
        return {**ctx.state.snapshot(), "instance": settings.instance_id}

    # -- admin: only shopsphere-ops calls these, with the admin token

    @app.get("/admin/state", dependencies=[Depends(admin)])
    async def admin_state():
        return {
            **ctx.state.snapshot(),
            "instance": settings.instance_id,
            "config": ctx.state.config,
            "flags": ctx.state.flags,
            "chaos_enabled": ctx.faults.enabled,
        }

    @app.post("/admin/version", dependencies=[Depends(admin)])
    async def admin_version(body: dict):
        version = str(body["version"])
        old = ctx.state.set_version(version)
        ctx.metrics.set_info(ctx.state.version, ctx.state.config_hash)
        ctx.log.info(
            f"Running version changed {old} -> {version}",
            logger="shopsphere.admin",
            attrs={"change.id": body.get("change_id"), "version.previous": old},
        )
        return {**ctx.state.snapshot(), "previous": old}

    @app.post("/admin/config", dependencies=[Depends(admin)])
    async def admin_config(body: dict):
        key = body["key"]
        try:
            old = ctx.state.config[key]
            ctx.state.set_config(key, _coerce(old, body["value"]))
        except KeyError:
            raise ApiError(404, "unknown_config_key", f"unknown config key {key}")
        ctx.metrics.set_info(ctx.state.version, ctx.state.config_hash)
        ctx.log.info(
            f"Config {key} changed {old} -> {ctx.state.config[key]}",
            logger="shopsphere.admin",
            attrs={"change.id": body.get("change_id")},
        )
        return {"key": key, "old": old, "new": ctx.state.config[key], "config_hash": ctx.state.config_hash}

    @app.post("/admin/flags", dependencies=[Depends(admin)])
    async def admin_flags(body: dict):
        flag = body["flag"]
        try:
            old = ctx.state.flags[flag]
            ctx.state.set_flag(flag, _coerce(old, body["value"]))
        except KeyError:
            raise ApiError(404, "unknown_flag", f"unknown flag {flag}")
        ctx.metrics.set_info(ctx.state.version, ctx.state.config_hash)
        ctx.log.info(
            f"Flag {flag} changed {old} -> {ctx.state.flags[flag]}",
            logger="shopsphere.admin",
            attrs={"change.id": body.get("change_id")},
        )
        return {"flag": flag, "old": old, "new": ctx.state.flags[flag]}

    @app.post("/admin/migrations", dependencies=[Depends(admin)])
    async def admin_migration(body: dict):
        if not ctx.dbs:
            raise ApiError(400, "no_database", "service has no database")
        for db in ctx.dbs:
            db.hold_lock(float(body.get("duration_s", 30)))
        ctx.log.info(
            f"Migration {body.get('name')} holding database lock for {body.get('duration_s', 30)}s",
            logger="shopsphere.admin",
            attrs={"change.id": body.get("change_id")},
        )
        return {"status": "running", "name": body.get("name")}

    @app.get("/admin/faults", dependencies=[Depends(admin)])
    async def admin_faults():
        return {"enabled": ctx.faults.enabled, "faults": [f.to_dict() for f in ctx.faults.active()]}

    @app.post("/admin/faults", dependencies=[Depends(admin)])
    async def admin_fault_add(body: dict):
        try:
            fault = ctx.faults.add(
                body["type"], body.get("params"), body.get("duration_s"), body.get("source", "manual"), body.get("id")
            )
        except ChaosDisabled:
            raise ApiError(403, "chaos_disabled", "fault injection is disabled")
        except ValueError as exc:
            raise ApiError(400, "invalid_fault", str(exc))
        return fault.to_dict()

    @app.delete("/admin/faults", dependencies=[Depends(admin)])
    async def admin_fault_clear(source: str | None = None):
        return {"removed": ctx.faults.clear(source)}

    @app.delete("/admin/faults/{fault_id}", dependencies=[Depends(admin)])
    async def admin_fault_remove(fault_id: str):
        return {"removed": 1 if ctx.faults.remove(fault_id) else 0}

    return app
