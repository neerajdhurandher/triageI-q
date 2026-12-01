"""Fault injection. Runs inside every service, enabled only with SHOPSPHERE_CHAOS_ENABLED=true.

Faults are never logged, never put in metrics labels and never appear in the change feed.
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass, field

from .ids import new_id

FAULT_TYPES = {
    "latency",
    "error",
    "exception",
    "dependency_timeout",
    "db_lock",
    "resource_pressure",
    "health_flap",
}

EXCEPTIONS: dict[str, type[BaseException]] = {
    "TypeError": TypeError,
    "ValueError": ValueError,
    "KeyError": KeyError,
    "RuntimeError": RuntimeError,
    "AttributeError": AttributeError,
    "TimeoutError": TimeoutError,
    "ConnectionError": ConnectionError,
    "ZeroDivisionError": ZeroDivisionError,
}


class ChaosDisabled(Exception):
    pass


class DependencyTimeout(Exception):
    """Raised by the dependency client; also produced by `dependency_timeout` faults."""

    def __init__(self, dependency: str, message: str = ""):
        super().__init__(message or f"timeout calling {dependency}")
        self.dependency = dependency


@dataclass
class Fault:
    id: str
    type: str
    params: dict
    expires_at: float | None
    source: str = "manual"
    created_at: float = field(default_factory=time.time)

    def expired(self, now: float | None = None) -> bool:
        return self.expires_at is not None and (now or time.time()) >= self.expires_at

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "type": self.type,
            "params": self.params,
            "source": self.source,
            "expires_at": self.expires_at,
            "created_at": self.created_at,
        }


def _route_matches(pattern: str | None, route: str) -> bool:
    if not pattern or pattern == "*":
        return True
    if pattern.endswith("*"):
        return route.startswith(pattern[:-1])
    return pattern == route


class FaultEngine:
    def __init__(self, enabled: bool, seed: int | None = None):
        self.enabled = enabled
        self._faults: dict[str, Fault] = {}
        self._rng = random.Random(seed)

    # -- management

    def add(
        self,
        type: str,
        params: dict | None = None,
        duration_s: float | None = None,
        source: str = "manual",
        fault_id: str | None = None,
    ) -> Fault:
        if not self.enabled:
            raise ChaosDisabled("chaos disabled")
        if type not in FAULT_TYPES:
            raise ValueError(f"unknown fault type {type}")
        fault = Fault(
            id=fault_id or new_id("flt"),
            type=type,
            params=dict(params or {}),
            expires_at=time.time() + duration_s if duration_s else None,
            source=source,
        )
        self._faults[fault.id] = fault
        return fault

    def remove(self, fault_id: str) -> bool:
        return self._faults.pop(fault_id, None) is not None

    def clear(self, source_prefix: str | None = None) -> int:
        doomed = [f.id for f in self._faults.values() if source_prefix is None or f.source.startswith(source_prefix)]
        for fid in doomed:
            del self._faults[fid]
        return len(doomed)

    def active(self, type: str | None = None) -> list[Fault]:
        now = time.time()
        for fid in [f.id for f in self._faults.values() if f.expired(now)]:
            del self._faults[fid]
        return [f for f in self._faults.values() if type is None or f.type == type]

    def _roll(self, fault: Fault) -> bool:
        return self._rng.random() < float(fault.params.get("probability", 1.0))

    # -- effects

    async def apply_inbound(self, route: str, method: str) -> tuple[int, dict] | None:
        """Applies latency and error faults to an inbound route. Returns a response override for `error`."""
        if not self._faults:
            return None
        override = None
        for fault in self.active():
            if fault.type not in ("latency", "error"):
                continue
            if fault.params.get("dependency"):
                continue
            if not _route_matches(fault.params.get("route"), route):
                continue
            if fault.params.get("method") and fault.params["method"].upper() != method.upper():
                continue
            if not self._roll(fault):
                continue
            if fault.type == "latency":
                await asyncio.sleep(float(fault.params.get("delay_ms", 1000)) / 1000)
            elif override is None:
                override = (int(fault.params.get("status", 500)), {"error": "internal_error", "message": "internal error"})
        return override

    async def apply_dependency(self, dependency: str, timeout_s: float) -> None:
        if not self._faults:
            return
        for fault in self.active():
            if fault.type not in ("latency", "dependency_timeout"):
                continue
            if fault.params.get("dependency") != dependency:
                continue
            if not self._roll(fault):
                continue
            if fault.type == "latency":
                await asyncio.sleep(float(fault.params.get("delay_ms", 1000)) / 1000)
            else:
                await asyncio.sleep(timeout_s)
                raise DependencyTimeout(dependency)

    def check(self, point: str) -> None:
        """Called at a named code point. Raises the configured exception when an `exception` fault matches."""
        if not self._faults:
            return
        for fault in self.active("exception"):
            if fault.params.get("point") != point or not self._roll(fault):
                continue
            exc_type = EXCEPTIONS.get(fault.params.get("exception", "RuntimeError"), RuntimeError)
            raise exc_type(fault.params.get("message", "unexpected failure"))

    def db_lock_remaining(self, db_name: str) -> float:
        remaining = 0.0
        now = time.time()
        for fault in self.active("db_lock"):
            if fault.params.get("db") in (None, "*", db_name) and fault.expires_at:
                remaining = max(remaining, fault.expires_at - now)
        return remaining

    def pressure(self) -> tuple[float, float]:
        """(memory bytes, disk ratio) added by `resource_pressure` faults."""
        memory = disk = 0.0
        for fault in self.active("resource_pressure"):
            if fault.params.get("resource", "memory") == "memory":
                memory += float(fault.params.get("bytes", 512 * 1024 * 1024))
            else:
                disk += float(fault.params.get("ratio", 0.4))
        return memory, disk

    async def health_flap(self) -> bool:
        """Returns True when /health/ready should fail. May sleep first to simulate a slow probe."""
        for fault in self.active("health_flap"):
            if not self._roll(fault):
                continue
            delay = float(fault.params.get("delay_ms", 0))
            if delay:
                await asyncio.sleep(delay / 1000)
            if fault.params.get("mode", "fail") == "fail":
                return True
        return False
