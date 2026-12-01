"""Structured JSON logging and the batching shipper to humio-log-mcp (schema: humio-log-mcp §4)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Callable

import httpx

from . import tracing
from .errors import error_location, error_stack, format_location
from .ids import iso_ms
from .settings import Settings

LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40, "FATAL": 50}
INGEST_PATH = "/api/v1/ingest/humio-structured"
BATCH_SIZE = 500
FLUSH_INTERVAL_S = 1.0
SPOOL_MAX_BYTES = 20 * 1024 * 1024
_COMMON_DIR = str(Path(__file__).resolve().parent)


def _caller_location() -> str:
    frame = sys._getframe(2)
    while frame is not None and frame.f_code.co_filename.startswith(_COMMON_DIR):
        frame = frame.f_back
    if frame is None:
        return "unknown:unknown"
    return format_location(frame.f_code.co_filename, frame.f_code.co_name)


class LogShipper:
    """Batches every second or 500 events. Falls back to a JSON Lines spool that is replayed later."""

    def __init__(self, settings: Settings, service: str, *, min_level: str = "INFO"):
        self.settings = settings
        self.service = service
        self.min_level = LEVELS[min_level]
        self.enabled = bool(settings.humio_enabled and settings.humio_url)
        self._queue: deque[dict] = deque(maxlen=20000)
        self._tasks: list[asyncio.Task] = []
        self._client: httpx.AsyncClient | None = None
        self._backoff_until = 0.0
        self._backoff = 2.0
        self.sent = 0
        self.spooled = 0
        spool_dir = Path(settings.log_spool_dir)
        self.spool_path = spool_dir / f"{settings.instance_id}.jsonl"

    def enqueue(self, event: dict) -> None:
        if self.enabled and LEVELS.get(event.get("level", "INFO"), 20) >= self.min_level:
            self._queue.append(event)

    async def start(self) -> None:
        if not self.enabled:
            return
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(2.0, connect=1.0))
        self._tasks = [asyncio.create_task(self._flush_loop()), asyncio.create_task(self._replay_loop())]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._tasks = []
        if self._client is not None:
            await self._flush(force=True)
            await self._client.aclose()
            self._client = None

    # -- internals

    def _payload(self, events: list[dict]) -> list[dict]:
        groups: dict[tuple, dict] = {}
        for ev in events:
            tags = (ev.get("#repo", "shopsphere"), ev.get("#service", self.service), ev.get("#env", self.settings.env))
            group = groups.setdefault(
                tags, {"tags": {"repo": tags[0], "service": tags[1], "env": tags[2]}, "events": []}
            )
            attrs = {k: v for k, v in ev.items() if not k.startswith("#") and k != "@timestamp"}
            group["events"].append({"timestamp": ev["@timestamp"], "attributes": attrs})
        return list(groups.values())

    async def _post(self, events: list[dict]) -> bool:
        if self._client is None:
            return False
        headers = {"Content-Type": "application/json"}
        if self.settings.humio_ingest_token:
            headers["Authorization"] = f"Bearer {self.settings.humio_ingest_token}"
        try:
            resp = await self._client.post(
                self.settings.humio_url.rstrip("/") + INGEST_PATH, json=self._payload(events), headers=headers
            )
            return resp.status_code < 300
        except httpx.HTTPError:
            return False

    async def _flush(self, force: bool = False) -> None:
        while self._queue:
            batch = [self._queue.popleft() for _ in range(min(BATCH_SIZE, len(self._queue)))]
            if time.monotonic() < self._backoff_until and not force:
                self._spool(batch)
                continue
            if await self._post(batch):
                self.sent += len(batch)
                self._backoff = 2.0
                continue
            self._backoff_until = time.monotonic() + self._backoff
            self._backoff = min(self._backoff * 2, 30.0)
            self._spool(batch)

    def _spool(self, batch: list[dict]) -> None:
        try:
            self.spool_path.parent.mkdir(parents=True, exist_ok=True)
            if self.spool_path.exists() and self.spool_path.stat().st_size > SPOOL_MAX_BYTES:
                return
            with self.spool_path.open("a") as fh:
                for ev in batch:
                    fh.write(json.dumps(ev, separators=(",", ":")) + "\n")
            self.spooled += len(batch)
        except OSError:
            pass

    async def _flush_loop(self) -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.2)
            if len(self._queue) >= BATCH_SIZE or (self._queue and time.monotonic() - last >= FLUSH_INTERVAL_S):
                await self._flush()
                last = time.monotonic()

    async def _replay_loop(self) -> None:
        while True:
            await asyncio.sleep(5.0)
            if time.monotonic() < self._backoff_until or not self.spool_path.exists():
                continue
            await self.replay_spool()

    async def replay_spool(self) -> int:
        if not self.spool_path.exists():
            return 0
        work = self.spool_path.with_suffix(".replaying")
        try:
            os.replace(self.spool_path, work)
        except OSError:
            return 0
        lines = work.read_text().splitlines()
        replayed = 0
        for i in range(0, len(lines), BATCH_SIZE):
            chunk = lines[i : i + BATCH_SIZE]
            events = [json.loads(line) for line in chunk if line.strip()]
            if events and not await self._post(events):
                self._backoff_until = time.monotonic() + self._backoff
                self._spool_raw(lines[i:])
                break
            replayed += len(events)
        work.unlink(missing_ok=True)
        self.sent += replayed
        return replayed

    def _spool_raw(self, lines: list[str]) -> None:
        with self.spool_path.open("a") as fh:
            fh.write("\n".join(lines) + "\n")


class ServiceLogger:
    def __init__(self, settings: Settings, service: str, version_fn: Callable[[], str], shipper: LogShipper | None):
        self.settings = settings
        self.service = service
        self.version_fn = version_fn
        self.shipper = shipper

    def emit(
        self,
        level: str,
        message: str,
        *,
        logger: str = "app",
        kind: str = "app",
        exc: BaseException | None = None,
        attrs: dict | None = None,
        host: str | None = None,
        service: str | None = None,
        version: str | None = None,
        **fields,
    ) -> dict:
        event = {
            "@timestamp": iso_ms(),
            "#repo": "shopsphere",
            "#service": service or self.service,
            "#env": self.settings.env,
            "host": host or self.settings.instance_id,
            "version": version or self.version_fn(),
            "level": level,
            "logger": logger,
            "message": message,
            "event.kind": kind,
            "event_id": uuid.uuid4().hex,
        }
        req = tracing.current()
        if req is not None:
            event["trace_id"] = req.trace_id
            event["span_id"] = req.span_id
            event["request_id"] = req.request_id
            if req.user_ref:
                event["user_ref"] = req.user_ref
        if exc is not None:
            event["error.type"] = type(exc).__name__
            event["error.message"] = str(exc)[:500]
            event["error.location"] = getattr(exc, "location", None) or error_location(exc)
            event["error.stack"] = error_stack(exc)
        elif level in ("ERROR", "FATAL"):
            event["error.type"] = fields.pop("error_type", "AppError")
            event["error.message"] = fields.pop("error_message", message)[:500]
            event["error.location"] = fields.pop("error_location", None) or _caller_location()
        event.update({k: v for k, v in fields.items() if v is not None})
        if attrs:
            event.update(attrs)
        self._write(event)
        return event

    def _write(self, event: dict) -> None:
        if self.settings.log_stdout and LEVELS.get(event["level"], 20) >= LEVELS["INFO"]:
            print(json.dumps(event, separators=(",", ":")), file=sys.stdout, flush=True)
        if self.shipper is not None:
            self.shipper.enqueue(event)

    def debug(self, message: str, **kw):
        return self.emit("DEBUG", message, **kw)

    def info(self, message: str, **kw):
        return self.emit("INFO", message, **kw)

    def warn(self, message: str, **kw):
        return self.emit("WARN", message, **kw)

    def error(self, message: str, **kw):
        return self.emit("ERROR", message, **kw)
