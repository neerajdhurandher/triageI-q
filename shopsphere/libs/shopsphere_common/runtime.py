"""Runtime version, config and flag state that `shopsphere-ops` changes through `/admin/*`."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable

from .ids import iso_s, utc_now


def git_sha_for(service: str, version: str) -> str:
    return hashlib.sha1(f"{service}@{version}".encode()).hexdigest()[:7]


class RuntimeState:
    def __init__(
        self,
        service: str,
        version: str,
        config_defaults: dict[str, Any] | None = None,
        flag_defaults: dict[str, Any] | None = None,
        state_path: Path | None = None,
    ):
        self.service = service
        self.version = version
        self.deployed_at = iso_s()
        self.config: dict[str, Any] = dict(config_defaults or {})
        self.flags: dict[str, Any] = dict(flag_defaults or {})
        self._state_path = state_path
        self._listeners: dict[str, list[Callable[[Any], None]]] = {}
        self._load()

    @property
    def git_sha(self) -> str:
        return git_sha_for(self.service, self.version)

    @property
    def config_hash(self) -> str:
        blob = json.dumps({"config": self.config, "flags": self.flags}, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()[:12]

    def on_change(self, key: str, callback: Callable[[Any], None]) -> None:
        self._listeners.setdefault(key, []).append(callback)

    def set_version(self, version: str) -> str:
        old, self.version = self.version, version
        self.deployed_at = iso_s(utc_now())
        self._save()
        return old

    def set_config(self, key: str, value: Any) -> Any:
        if key not in self.config:
            raise KeyError(key)
        old = self.config[key]
        self.config[key] = value
        self._save()
        for cb in self._listeners.get(key, []):
            cb(value)
        return old

    def set_flag(self, flag: str, value: Any) -> Any:
        if flag not in self.flags:
            raise KeyError(flag)
        old = self.flags[flag]
        self.flags[flag] = value
        self._save()
        for cb in self._listeners.get(flag, []):
            cb(value)
        return old

    def snapshot(self) -> dict:
        return {
            "service": self.service,
            "version": self.version,
            "git_sha": self.git_sha,
            "config_hash": self.config_hash,
            "deployed_at": self.deployed_at,
        }

    # -- persistence so a restarted instance keeps its rolled-out version and config

    def _save(self) -> None:
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._state_path.write_text(
            json.dumps(
                {"version": self.version, "deployed_at": self.deployed_at, "config": self.config, "flags": self.flags}
            )
        )

    def _load(self) -> None:
        if self._state_path is None or not self._state_path.exists():
            return
        try:
            saved = json.loads(self._state_path.read_text())
        except (OSError, ValueError):
            return
        self.version = saved.get("version", self.version)
        self.deployed_at = saved.get("deployed_at", self.deployed_at)
        for key, value in saved.get("config", {}).items():
            if key in self.config:
                self.config[key] = value
        for key, value in saved.get("flags", {}).items():
            if key in self.flags:
                self.flags[key] = value
