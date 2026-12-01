"""Outbound calls to other services: timeouts, retries, circuit breaker, dependency logs and metrics."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Any, Callable

import httpx

from . import tracing
from .catalog import ServiceCatalog
from .faults import DependencyTimeout, FaultEngine
from .logs import ServiceLogger
from .metrics import Metrics


class DependencyError(Exception):
    def __init__(self, dependency: str, message: str = "", status: int | None = None, body: Any = None):
        super().__init__(message or f"{dependency} call failed")
        self.dependency = dependency
        self.status = status
        self.body = body


class DependencyTimeoutError(DependencyError):
    pass


class CircuitOpenError(DependencyError):
    pass


class CircuitBreaker:
    """Opens when the failure ratio over the window reaches the threshold. Half-open probes after `open_s`."""

    def __init__(self, settings_fn: Callable[[], dict]):
        self._settings = settings_fn
        self._events: deque[tuple[float, bool]] = deque()
        self._opened_at: float | None = None
        self._probing = False

    @property
    def state(self) -> str:
        if self._opened_at is None:
            return "closed"
        return "half_open" if self._probing else "open"

    def allow(self) -> bool:
        if self._opened_at is None:
            return True
        if time.monotonic() - self._opened_at >= self._settings()["open_s"] and not self._probing:
            self._probing = True
            return True
        return False

    def record(self, success: bool) -> None:
        cfg = self._settings()
        now = time.monotonic()
        if self._probing:
            self._probing = False
            if success:
                self._opened_at = None
                self._events.clear()
            else:
                self._opened_at = now
            return
        self._events.append((now, success))
        while self._events and now - self._events[0][0] > cfg["window_s"]:
            self._events.popleft()
        total = len(self._events)
        failures = sum(1 for _, ok in self._events if not ok)
        if total >= cfg["min_calls"] and failures / total >= cfg["failure_ratio"]:
            self._opened_at = now


class DependencyClient:
    def __init__(
        self,
        *,
        dependency: str,
        catalog: ServiceCatalog,
        http: Callable[[], httpx.AsyncClient],
        config: Callable[[str, Any], Any],
        faults: FaultEngine,
        metrics: Metrics,
        log: ServiceLogger,
        timeout_key: str | None = None,
        retries_key: str | None = None,
        default_timeout_ms: int = 2000,
        default_retries: int = 0,
        breaker: CircuitBreaker | None = None,
    ):
        self.dependency = dependency
        self._catalog = catalog
        self._http = http
        self._config = config
        self._faults = faults
        self._metrics = metrics
        self._log = log
        self._timeout_key = timeout_key
        self._retries_key = retries_key
        self._default_timeout_ms = default_timeout_ms
        self._default_retries = default_retries
        self.breaker = breaker

    def _timeout_s(self, override_ms: int | None) -> float:
        if override_ms is not None:
            return override_ms / 1000
        if self._timeout_key:
            return float(self._config(self._timeout_key, self._default_timeout_ms)) / 1000
        return self._default_timeout_ms / 1000

    def _retries(self, override: int | None) -> int:
        if override is not None:
            return override
        if self._retries_key:
            return int(self._config(self._retries_key, self._default_retries))
        return self._default_retries

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict | None = None,
        headers: dict | None = None,
        timeout_ms: int | None = None,
        retries: int | None = None,
        route: str | None = None,
    ) -> httpx.Response:
        """Returns the response for any status below 500. Raises DependencyError for failures."""
        timeout_s = self._timeout_s(timeout_ms)
        attempts = self._retries(retries) + 1
        last: DependencyError | None = None
        for attempt in range(attempts):
            try:
                return await self._attempt(method, path, json, params, headers or {}, timeout_s, route or path)
            except CircuitOpenError:
                raise
            except DependencyError as exc:
                last = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.05 * (attempt + 1))
        assert last is not None
        raise last

    async def _attempt(self, method, path, body, params, headers, timeout_s, route_label) -> httpx.Response:
        if self.breaker is not None and not self.breaker.allow():
            self._record("circuit_open", 0.0, method, route_label, None)
            raise CircuitOpenError(self.dependency, "circuit open")
        instance = self._catalog.pick(self._service_name())
        trace_headers, _ = tracing.outbound_headers()
        started = time.perf_counter()
        status: int | None = None
        try:
            async with asyncio.timeout(timeout_s):
                await self._faults.apply_dependency(self.dependency, timeout_s)
                resp = await self._http().request(
                    method, instance.base + path, json=body, params=params, headers={**trace_headers, **headers}
                )
            status = resp.status_code
        except (TimeoutError, httpx.TimeoutException, DependencyTimeout):
            self._finish("timeout", started, method, route_label, None)
            raise DependencyTimeoutError(self.dependency, f"timeout after {timeout_s:.1f}s")
        except httpx.HTTPError as exc:
            self._finish("error", started, method, route_label, None)
            raise DependencyError(self.dependency, f"{type(exc).__name__}: {exc}") from exc
        if status >= 500:
            self._finish("error", started, method, route_label, status)
            raise DependencyError(self.dependency, f"HTTP {status}", status=status, body=_safe_json(resp))
        self._finish("success", started, method, route_label, status)
        return resp

    def _service_name(self) -> str:
        return self.dependency

    def _finish(self, outcome, started, method, route, status) -> None:
        duration = time.perf_counter() - started
        if self.breaker is not None:
            self.breaker.record(outcome == "success")
        self._record(outcome, duration, method, route, status)

    def _record(self, outcome, duration, method, route, status) -> None:
        self._metrics.dependency_requests_total.labels(dependency=self.dependency, outcome=outcome).inc()
        self._metrics.dependency_request_duration_seconds.labels(dependency=self.dependency).observe(duration)
        attrs = {
            "dependency.name": self.dependency,
            "dependency.outcome": outcome,
            "http.method": method,
            "http.route": route,
            "duration_ms": round(duration * 1000, 1),
        }
        if status is not None:
            attrs["http.status_code"] = status
        level = "INFO" if outcome == "success" else "WARN"
        self._log.emit(
            level, f"{method} {self.dependency}{route} {outcome}", logger="shopsphere.client", kind="dependency", attrs=attrs
        )


def _safe_json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return resp.text[:200]
