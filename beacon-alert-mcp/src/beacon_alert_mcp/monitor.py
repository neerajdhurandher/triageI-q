import asyncio
import math
import time
from dataclasses import dataclass

import httpx
from prometheus_client.parser import text_string_to_metric_families

from .config import Target, seconds
from .rules import OPS, HealthRule, RulePack, ThresholdRule
from .store import Store, iso

MAX_SCRAPE_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class Probe:
    ok: bool
    status_code: int | None
    latency_ms: int
    error: str | None


async def probe(client: httpx.AsyncClient, target: Target) -> Probe:
    started = time.monotonic()
    try:
        async with asyncio.timeout(2), client.stream("GET", target.url + "/health/ready") as response:
            ok = response.is_success
            code, error = response.status_code, None if ok else f"HTTP {response.status_code}"
    except (httpx.RequestError, TimeoutError) as exc:
        ok, code, error = False, None, type(exc).__name__
    return Probe(ok, code, round((time.monotonic() - started) * 1000), error)


async def scrape(client: httpx.AsyncClient, target: Target, rules: list[ThresholdRule]) -> tuple[dict[str, float], str | None]:
    try:
        async with asyncio.timeout(5), client.stream("GET", target.url + "/metrics") as response:
            if not response.is_success:
                return {}, f"HTTP {response.status_code}"
            data = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(data) + len(chunk) > MAX_SCRAPE_BYTES:
                    return {}, "metrics response exceeds 2 MiB"
                data.extend(chunk)
        values: dict[str, float] = {}
        for family in text_string_to_metric_families(data.decode("utf-8")):
            for sample in family.samples:
                for rule in rules:
                    if sample.name != rule.metric or not math.isfinite(sample.value):
                        continue
                    labels = {**sample.labels, "service": target.service, "instance": target.instance}
                    if all(labels.get(k) == v for k, v in rule.match.items()):
                        values[rule.id] = max(values.get(rule.id, sample.value), sample.value)
        return values, None
    except (httpx.RequestError, TimeoutError, ValueError) as exc:
        return {}, f"{type(exc).__name__}: {str(exc)[:160]}"


class Monitor:
    def __init__(self, targets: list[Target], pack: RulePack, store: Store):
        self.targets, self.pack, self.store = targets, pack, store
        self.latest: dict[tuple[Target, str], tuple[int, float]] = {}
        self.results = [{"service": t.service, "instance": t.instance, "up": None, "ok": None,
                         "last_scrape_at": None} for t in targets]
        self.last_tick_ms: int | None = None

    def health(self, service: str | None = None) -> dict:
        return {"targets": [r for r in self.results if service is None or r["service"] == service],
                "last_evaluation_at": iso(self.last_tick_ms) if self.last_tick_ms is not None else None}

    async def tick(self, client: httpx.AsyncClient, ts_ms: int | None = None) -> None:
        async def collect(target: Target):
            rules = [r for r in self.pack.rules.values() if r.enabled and r.service in ("*", target.service)]
            readiness, metrics = await asyncio.gather(probe(client, target),
                                                      scrape(client, target, [r for r in rules if isinstance(r, ThresholdRule)]))
            return target, rules, readiness, metrics

        collected = await asyncio.gather(*(collect(t) for t in self.targets))
        ts = time.time_ns() // 1_000_000 if ts_ms is None else ts_ms
        results = []
        with self.store.connect() as db:
            for target, rules, readiness, (values, error) in collected:
                results.append({"service": target.service, "instance": target.instance, "up": int(error is None),
                                "scrape_error": error, "last_scrape_at": iso(ts), "ok": readiness.ok,
                                "status_code": readiness.status_code, "latency_ms": readiness.latency_ms,
                                "probe_error": readiness.error})
                for rule in rules:
                    if isinstance(rule, HealthRule):
                        value, condition = float(readiness.ok), not readiness.ok
                    else:
                        key = (target, rule.id)
                        if rule.id in values:
                            self.latest[key] = (ts, values[rule.id])
                        last = self.latest.get(key)
                        value = last[1] if last and ts - last[0] <= 1000 * seconds(rule.window) else None
                        condition = OPS[rule.op](value, rule.threshold) if value is not None else None
                    self.store.observe(db, rule, self.pack.version, target, ts, condition, value)
        self.results, self.last_tick_ms = results, ts

    async def run(self, client: httpx.AsyncClient, interval: int) -> None:
        while True:
            started = time.monotonic()
            await self.tick(client)
            await asyncio.sleep(max(0, interval - (time.monotonic() - started)))
