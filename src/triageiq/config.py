import math
import os
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Rules(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rule_version: str
    cluster_window_hours: int = Field(gt=0)
    lookback_minutes: int = Field(gt=0)
    change_tau_minutes: int = Field(gt=0)
    spike_multiplier: int = Field(gt=1)
    weights: dict[str, float]
    thresholds: dict[str, float]

    @model_validator(mode="after")
    def check_rules(self) -> Self:
        signals = {"severity", "blast_radius", "velocity", "impact", "recurrence", "change_proximity"}
        if (self.weights.keys() != signals or not math.isclose(sum(self.weights.values()), 1)
                or not all(0 <= weight <= 1 for weight in self.weights.values())):
            raise ValueError("specify one nonnegative weight per signal summing to one")
        if set(self.thresholds) != {"Normal", "High", "Critical", "Blocker"}:
            raise ValueError("expected Normal, High, Critical and Blocker thresholds")
        normal, high, critical, blocker = (self.thresholds[k] for k in ("Normal", "High", "Critical", "Blocker"))
        if not 0 < normal < high < critical < blocker <= 100:
            raise ValueError("class thresholds must increase from Normal to Blocker")
        return self


class Dependency(BaseModel):
    service: str
    kind: str


class Service(BaseModel):
    name: str
    owner_team: str
    tier: Literal[0, 1, 2, 3, "external", "n/a"]
    jira_component: str | None = None
    depends_on: list[Dependency] = Field(default_factory=list)


class Catalog(BaseModel):
    services: list[Service]

    def resolve(self, candidates: list[str]) -> str:
        return next((s.name for c in candidates for s in self.services if c in (s.name, s.jira_component)), "unknown")

    def get(self, name: str) -> Service | None:
        return next((s for s in self.services if s.name == name), None)

    def dependents(self, name: str) -> int:
        return sum(any(d.service == name and d.kind != "control" for d in s.depends_on) for s in self.services)


def load_config() -> tuple[Rules, Catalog]:
    rules = Rules.model_validate(yaml.safe_load(Path("config/triageiq.yaml").read_text()))
    catalog = Path(os.environ.get("SHOPSPHERE_CATALOG_PATH", "fixtures/catalog/services.yaml"))
    return rules, Catalog.model_validate(yaml.safe_load(catalog.read_text()))
