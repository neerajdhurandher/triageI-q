"""Async SQLite access with a configurable connection pool.

The pool limit, the simulated per-query latency and the migration lock are all runtime-tunable so that
config-change and migration scenarios have real effects on request latency and errors.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

from .faults import FaultEngine
from .metrics import Metrics


class PoolTimeout(Exception):
    """No connection became available within the acquire timeout."""


class DatabaseLocked(Exception):
    """The database is held by a migration or a `db_lock` fault."""


class Conn:
    def __init__(self, raw: sqlite3.Connection, db: "Database"):
        self.raw = raw
        self._db = db

    async def _run(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        latency = self._db.latency_s()
        if latency:
            await asyncio.sleep(latency)
        return await asyncio.to_thread(fn, self.raw)

    async def execute(self, sql: str, params: tuple | list = ()) -> int:
        def op(c: sqlite3.Connection) -> int:
            return c.execute(sql, params).rowcount

        return await self._run(op)

    async def insert(self, sql: str, params: tuple | list = ()) -> int:
        def op(c: sqlite3.Connection) -> int:
            return c.execute(sql, params).lastrowid

        return await self._run(op)

    async def fetchall(self, sql: str, params: tuple | list = ()) -> list[dict]:
        def op(c: sqlite3.Connection) -> list[dict]:
            return [dict(r) for r in c.execute(sql, params).fetchall()]

        return await self._run(op)

    async def fetchone(self, sql: str, params: tuple | list = ()) -> dict | None:
        rows = await self.fetchall(sql, params)
        return rows[0] if rows else None

    async def run(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        """Runs several statements in one thread hop, for example a transaction."""
        return await self._run(fn)

    async def run_tx(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        def op(c: sqlite3.Connection) -> Any:
            c.execute("BEGIN IMMEDIATE")
            try:
                result = fn(c)
                c.execute("COMMIT")
                return result
            except BaseException:
                c.execute("ROLLBACK")
                raise

        return await self._run(op)


class Database:
    def __init__(
        self,
        path: str | Path,
        *,
        name: str,
        pool_size: int = 10,
        acquire_timeout_s: float = 1.0,
        latency_fn: Callable[[], float] | None = None,
        metrics: Metrics | None = None,
        faults: FaultEngine | None = None,
    ):
        self.path = Path(path)
        self.name = name
        self.pool_size = pool_size
        self.acquire_timeout_s = acquire_timeout_s
        self._latency_fn = latency_fn
        self._metrics = metrics
        self._faults = faults
        self._in_use = 0
        self._idle: list[sqlite3.Connection] = []
        self._lock_until = 0.0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._publish()

    def latency_s(self) -> float:
        return self._latency_fn() if self._latency_fn else 0.0

    def _publish(self) -> None:
        if self._metrics is not None:
            self._metrics.db_pool_connections_in_use.set(self._in_use)
            self._metrics.db_pool_connections_max.set(self.pool_size)

    def resize(self, size: int) -> None:
        self.pool_size = max(1, int(size))
        self._publish()

    def hold_lock(self, seconds: float) -> None:
        """Simulates a migration holding the database lock."""
        self._lock_until = max(self._lock_until, time.time() + seconds)

    def lock_remaining(self) -> float:
        remaining = self._lock_until - time.time()
        if self._faults is not None:
            remaining = max(remaining, self._faults.db_lock_remaining(self.name))
        return max(0.0, remaining)

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=10.0)
        conn.row_factory = sqlite3.Row
        # Switching a fresh file to WAL is not covered by the busy timeout when sibling instances start together.
        for attempt in range(100):
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError:
                if attempt == 99:
                    raise
                time.sleep(0.1)
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    async def _acquire(self, timeout_s: float) -> sqlite3.Connection:
        deadline = time.monotonic() + timeout_s
        while True:
            locked = self.lock_remaining()
            if locked > 0:
                if time.monotonic() + min(locked, 0.05) > deadline:
                    raise DatabaseLocked(f"database {self.name} is locked")
                await asyncio.sleep(0.02)
                continue
            if self._in_use < self.pool_size:
                self._in_use += 1
                self._publish()
                break
            if time.monotonic() >= deadline:
                raise PoolTimeout(f"connection pool exhausted for {self.name} (size {self.pool_size})")
            await asyncio.sleep(0.005)
        return self._idle.pop() if self._idle else await asyncio.to_thread(self._open)

    def _release(self, raw: sqlite3.Connection) -> None:
        self._in_use -= 1
        if len(self._idle) < 32:
            self._idle.append(raw)
        else:
            raw.close()
        self._publish()

    @asynccontextmanager
    async def connection(self, timeout_s: float | None = None):
        raw = await self._acquire(self.acquire_timeout_s if timeout_s is None else timeout_s)
        try:
            yield Conn(raw, self)
        finally:
            self._release(raw)

    async def init_schema(self, script: str) -> None:
        def op() -> None:
            conn = self._open()
            try:
                conn.executescript(script)
            finally:
                conn.close()

        await asyncio.to_thread(op)

    async def ping(self, timeout_s: float = 0.5) -> None:
        async with self.connection(timeout_s=timeout_s) as conn:
            await conn.fetchone("SELECT 1 AS ok")

    def close(self) -> None:
        for raw in self._idle:
            raw.close()
        self._idle.clear()
