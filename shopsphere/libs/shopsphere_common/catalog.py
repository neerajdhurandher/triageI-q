"""Service catalog loader. `catalog/services.yaml` is the single source of service metadata."""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import count
from pathlib import Path
from urllib.parse import urlparse

import yaml


@dataclass
class Instance:
    id: str
    url: str
    path_prefix: str = ""

    @property
    def port(self) -> int:
        return urlparse(self.url).port or 80

    @property
    def base(self) -> str:
        return self.url.rstrip("/") + self.path_prefix


@dataclass
class ServiceEntry:
    name: str
    tier: int | str = 1
    owner_team: str = ""
    slack_route: str | None = None
    jira_component: str | None = None
    slo: dict = field(default_factory=dict)
    depends_on: list[dict] = field(default_factory=list)
    instances: list[Instance] = field(default_factory=list)
    version: str = "1.0.0"
    module: str | None = None
    virtual: bool = False


class ServiceCatalog:
    def __init__(self, entries: list[ServiceEntry]):
        self._entries = {e.name: e for e in entries}
        self._rr: dict[str, count] = {}

    @classmethod
    def load(cls, path: str | Path) -> "ServiceCatalog":
        raw = yaml.safe_load(Path(path).read_text())
        entries = []
        for item in raw["services"]:
            entries.append(
                ServiceEntry(
                    name=item["name"],
                    tier=item.get("tier", 1),
                    owner_team=item.get("owner_team", ""),
                    slack_route=item.get("slack_route"),
                    jira_component=item.get("jira_component"),
                    slo=item.get("slo", {}),
                    depends_on=item.get("depends_on", []),
                    version=str(item.get("version", "1.0.0")),
                    module=item.get("module"),
                    virtual=bool(item.get("virtual", False)),
                    instances=[
                        Instance(i["id"], i["url"], i.get("path_prefix", "")) for i in item.get("instances", [])
                    ],
                )
            )
        return cls(entries)

    def names(self) -> list[str]:
        return list(self._entries)

    def entries(self) -> list[ServiceEntry]:
        return list(self._entries.values())

    def get(self, name: str) -> ServiceEntry:
        return self._entries[name]

    def instances(self, name: str) -> list[Instance]:
        return self._entries[name].instances

    def pick(self, name: str) -> Instance:
        instances = self.instances(name)
        counter = self._rr.setdefault(name, count())
        return instances[next(counter) % len(instances)]

    def instance_by_id(self, instance_id: str) -> tuple[ServiceEntry, Instance]:
        for entry in self._entries.values():
            if entry.virtual:
                continue
            for inst in entry.instances:
                if inst.id == instance_id:
                    return entry, inst
        raise KeyError(instance_id)
