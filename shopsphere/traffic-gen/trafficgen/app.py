"""Synthetic shopper traffic for ShopSphere.

Journeys run through the api-gateway only. `rps` is the rate of HTTP requests sent to the gateway,
shaped by a sine wave and steered at runtime through shopsphere-ops (`GET /api/traffic`).
"""

from __future__ import annotations

import asyncio
import datetime
import math
import os
import random
import time
import uuid
from collections import Counter
from dataclasses import dataclass

import httpx

from shopsphere_common.catalog import ServiceCatalog
from shopsphere_common.settings import resolve_catalog_path

JOURNEYS = (("browse", 60), ("add_to_cart", 25), ("checkout", 10), ("sign_in", 5))
CATEGORIES = ["cat_home", "cat_kitchen", "cat_outdoor", "cat_office", "cat_wellness", "cat_pets", "cat_toys", "cat_travel"]
SEARCH_TERMS = ["lamp", "oak", "steel", "bag", "mat", "bowl", "linen", "kettle", "pillow", "puzzle"]
WALLETS = ["applepay", "googlepay", "paypal"]
BRANDS = ["visa", "mastercard", "amex"]


def _flag(value: str | None, default: bool) -> bool:
    return default if value is None else value.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class TrafficConfig:
    rps: float = 15.0
    enabled: bool = True
    seed: int = 42
    wave_minutes: float = 60.0
    wave_amplitude: float = 0.3
    users: int = 500
    products: int = 200
    workers: int = 64
    timeout_s: float = 15.0
    ops_poll_s: float = 5.0
    stats_every_s: float = 30.0
    catalog_path: str = "catalog/services.yaml"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "TrafficConfig":
        e = env if env is not None else os.environ
        return cls(
            rps=float(e.get("TRAFFIC_RPS", "15")),
            enabled=_flag(e.get("TRAFFIC_ENABLED"), True),
            seed=int(e.get("SIM_SEED", "42")),
            wave_minutes=float(e.get("TRAFFIC_WAVE_MINUTES", "60")),
            wave_amplitude=float(e.get("TRAFFIC_WAVE_AMPLITUDE", "0.3")),
            users=int(e.get("TRAFFIC_USERS", "500")),
            products=int(e.get("TRAFFIC_PRODUCTS", "200")),
            workers=int(e.get("TRAFFIC_WORKERS", "64")),
            timeout_s=float(e.get("TRAFFIC_TIMEOUT_S", "15")),
            catalog_path=resolve_catalog_path(e.get("SHOPSPHERE_CATALOG_PATH", "catalog/services.yaml")),
        )


class Rate:
    """Target request rate: base rps from ops, scaled by its multiplier and the sine wave."""

    def __init__(self, cfg: TrafficConfig):
        self.cfg = cfg
        self.rps = cfg.rps
        self.multiplier = 1.0
        self.ops_enabled = True
        self.started = time.monotonic()

    def current(self) -> float:
        if not (self.cfg.enabled and self.ops_enabled):
            return 0.0
        elapsed = time.monotonic() - self.started
        wave = 1.0 + self.cfg.wave_amplitude * math.sin(2 * math.pi * elapsed / (self.cfg.wave_minutes * 60))
        return max(0.0, self.rps * self.multiplier * wave)


class Pacer:
    """Hands out global request slots so the gateway sees the target rate regardless of worker count."""

    def __init__(self, rate: Rate):
        self.rate = rate
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            rps = self.rate.current()
            if rps <= 0:
                await asyncio.sleep(0.5)
                continue
            now = time.monotonic()
            async with self._lock:
                slot = max(self._next, now)
                self._next = min(slot + 1.0 / rps, now + 5.0)
            if slot > now:
                await asyncio.sleep(slot - now)
            return


class Shopper:
    def __init__(self, cfg: TrafficConfig, catalog: ServiceCatalog, pacer: Pacer):
        self.cfg = cfg
        self.catalog = catalog
        self.pacer = pacer
        self.http = httpx.AsyncClient(
            timeout=cfg.timeout_s,
            limits=httpx.Limits(max_connections=cfg.workers * 2, max_keepalive_connections=cfg.workers),
            headers={"User-Agent": "shopsphere-trafficgen/1.0"},
        )
        self.tokens: dict[str, tuple[str, float]] = {}
        self.stats: Counter[str] = Counter()

    async def close(self) -> None:
        await self.http.aclose()

    async def call(self, method: str, path: str, *, token: str | None = None, **kwargs) -> httpx.Response | None:
        await self.pacer.acquire()
        headers = kwargs.pop("headers", {})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        base = self.catalog.pick("api-gateway").base
        self.stats["sent"] += 1
        try:
            resp = await self.http.request(method, base + path, headers=headers, **kwargs)
        except httpx.HTTPError:
            self.stats["error"] += 1
            return None
        self.stats[f"{resp.status_code // 100}xx"] += 1
        return resp

    async def token_for(self, username: str) -> str | None:
        cached = self.tokens.get(username)
        if cached and cached[1] > time.monotonic():
            return cached[0]
        resp = await self.call("POST", "/api/auth/login", json={"username": username})
        if resp is None or resp.status_code != 200:
            return None
        data = resp.json()
        self.tokens[username] = (data["token"], time.monotonic() + float(data.get("expires_in", 3600)) * 0.8)
        return data["token"]

    def _product(self, rng: random.Random) -> str:
        if rng.random() < 0.2:
            index = min(self.cfg.products, int(rng.paretovariate(1.1)))
        else:
            index = rng.randint(1, self.cfg.products)
        return f"prd_{index:04d}"

    def _username(self, rng: random.Random) -> str:
        return f"shopper{rng.randint(1, self.cfg.users):04d}"

    async def browse(self, rng: random.Random) -> None:
        if rng.random() < 0.2:
            await self.call("GET", "/api/categories")
        params: dict[str, str | int] = {"page_size": 12, "page": rng.randint(1, 4)}
        roll = rng.random()
        if roll < 0.4:
            params["category"] = rng.choice(CATEGORIES)
        elif roll < 0.6:
            params["q"] = rng.choice(SEARCH_TERMS)
        await self.call("GET", "/api/products", params=params)
        for _ in range(rng.randint(1, 3)):
            await self.call("GET", f"/api/products/{self._product(rng)}")

    async def _fill_cart(self, rng: random.Random, token: str, lines: int) -> None:
        for _ in range(lines):
            await self.call("POST", "/api/cart/items", token=token, json={"product_id": self._product(rng), "qty": rng.randint(1, 2)})

    async def add_to_cart(self, rng: random.Random) -> None:
        username = self._username(rng)
        token = await self.token_for(username)
        if token is None:
            return
        await self._fill_cart(rng, token, rng.randint(1, 3))
        resp = await self.call("GET", "/api/cart", token=token)
        if resp is not None and resp.status_code == 401:
            self.tokens.pop(username, None)

    def _payment(self, rng: random.Random) -> dict:
        if rng.random() < 0.8:
            card = {
                "brand": rng.choice(BRANDS),
                "last4": f"{rng.randint(0, 9999):04d}",
                "exp_month": rng.randint(1, 12),
                "exp_year": datetime.date.today().year + rng.randint(1, 4),
            }
            return {"method": "card", "card": card}
        return {"method": "wallet", "wallet": {"provider": rng.choice(WALLETS)}}

    async def checkout(self, rng: random.Random) -> None:
        username = self._username(rng)
        token = await self.token_for(username)
        if token is None:
            return
        await self._fill_cart(rng, token, rng.randint(1, 3))
        body = {"payment": self._payment(rng), "shipping_speed": rng.choice(["standard", "standard", "express"])}
        key = str(uuid.UUID(int=rng.getrandbits(128), version=4))
        resp = await self.call("POST", "/api/checkout", token=token, json=body, headers={"Idempotency-Key": key})
        if resp is None:
            return
        if resp.status_code == 401:
            self.tokens.pop(username, None)
        elif resp.status_code == 201:
            self.stats["orders"] += 1
            if rng.random() < 0.3:
                await self.call("GET", f"/api/orders/{resp.json()['id']}", token=token)

    async def sign_in(self, rng: random.Random) -> None:
        username = self._username(rng)
        resp = await self.call("POST", "/api/auth/login", json={"username": username})
        if resp is None or resp.status_code != 200:
            return
        data = resp.json()
        self.tokens[username] = (data["token"], time.monotonic() + float(data.get("expires_in", 3600)) * 0.8)
        await self.call("GET", "/api/me", token=data["token"])

    async def journey(self, rng: random.Random) -> None:
        names, weights = zip(*JOURNEYS)
        name = rng.choices(names, weights)[0]
        self.stats[f"journey:{name}"] += 1
        await getattr(self, name)(rng)


async def worker(index: int, shopper: Shopper) -> None:
    rng = random.Random(f"{shopper.cfg.seed}:{index}")
    while True:
        try:
            await shopper.journey(rng)
        except Exception as exc:  # a bad response must never stop the generator
            shopper.stats["journey_error"] += 1
            print(f"journey failed: {type(exc).__name__}: {exc}", flush=True)
            await asyncio.sleep(1)


async def control_loop(cfg: TrafficConfig, catalog: ServiceCatalog, rate: Rate) -> None:
    try:
        ops = catalog.instances("shopsphere-ops")[0].base
    except (KeyError, IndexError):
        return
    async with httpx.AsyncClient(timeout=3.0) as http:
        while True:
            try:
                data = (await http.get(f"{ops}/api/traffic")).json()
                rate.rps = float(data.get("rps", rate.rps))
                rate.multiplier = float(data.get("multiplier", 1.0))
                rate.ops_enabled = bool(data.get("enabled", True))
            except (httpx.HTTPError, ValueError):
                pass
            await asyncio.sleep(cfg.ops_poll_s)


async def stats_loop(cfg: TrafficConfig, shopper: Shopper, rate: Rate) -> None:
    last = Counter()
    while True:
        await asyncio.sleep(cfg.stats_every_s)
        now = Counter(shopper.stats)
        delta = now - last
        last = now
        print(
            f"target_rps={rate.current():.1f} actual_rps={delta['sent'] / cfg.stats_every_s:.1f} "
            f"2xx={delta['2xx']} 4xx={delta['4xx']} 5xx={delta['5xx']} errors={delta['error']} orders={delta['orders']}",
            flush=True,
        )


async def wait_for_gateway(catalog: ServiceCatalog, timeout_s: float = 90.0) -> None:
    deadline = time.monotonic() + timeout_s
    async with httpx.AsyncClient(timeout=2.0) as http:
        while time.monotonic() < deadline:
            try:
                if (await http.get(catalog.pick("api-gateway").base + "/health/live")).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(1)


async def run(cfg: TrafficConfig) -> None:
    catalog = ServiceCatalog.load(cfg.catalog_path)
    rate = Rate(cfg)
    shopper = Shopper(cfg, catalog, Pacer(rate))
    print(f"traffic-gen starting: rps={cfg.rps} enabled={cfg.enabled} seed={cfg.seed} workers={cfg.workers}", flush=True)
    await wait_for_gateway(catalog)
    try:
        await asyncio.gather(
            control_loop(cfg, catalog, rate),
            stats_loop(cfg, shopper, rate),
            *(worker(i, shopper) for i in range(cfg.workers)),
        )
    finally:
        await shopper.close()


def main() -> None:
    try:
        asyncio.run(run(TrafficConfig.from_env()))
    except KeyboardInterrupt:
        pass
