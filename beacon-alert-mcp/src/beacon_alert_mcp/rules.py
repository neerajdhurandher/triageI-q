import hashlib
import operator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, TypeAdapter, field_validator

from .config import Duration, Name

Severity = Literal["critical", "major", "minor", "warning", "info"]
OPS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le}


class CommonRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Name
    name: Name
    service: Name
    severity: Severity
    for_time: Duration = Field(default="0s", alias="for")
    keep_firing_for: Duration = "0s"
    enabled: bool = True


class HealthRule(CommonRule):
    type: Literal["health"]
    path: Literal["/health/ready"] = "/health/ready"
    timeout: Literal["2s"] = "2s"
    failures_to_fire: Literal[1] = 1
    successes_to_resolve: Literal[1] = 1


class ThresholdRule(CommonRule):
    type: Literal["threshold"]
    metric: Name
    match: dict[str, str] = Field(default_factory=dict)
    function: Literal["last"]
    window: Duration
    op: Literal[">", ">=", "<", "<="]
    threshold: FiniteFloat

    @field_validator("match")
    @classmethod
    def equality_only(cls, labels: dict[str, str]) -> dict[str, str]:
        if any(value.startswith("=~") for value in labels.values()):
            raise ValueError("this rule pack supports equality matchers only")
        return labels


Rule = Annotated[HealthRule | ThresholdRule, Field(discriminator="type")]


@dataclass(frozen=True)
class RulePack:
    version: str
    rules: dict[str, Rule]

    @classmethod
    def load(cls, path: Path) -> "RulePack":
        raw = path.read_bytes()
        rules = TypeAdapter(list[Rule]).validate_python(yaml.safe_load(raw))
        indexed = {rule.id: rule for rule in rules}
        if len(indexed) != len(rules) or not 1 <= len(rules) <= 256:
            raise ValueError(f"{path}: expected 1 to 256 rules with unique IDs")
        return cls(hashlib.sha256(raw).hexdigest()[:8], indexed)

    def get(self, rule_id: str) -> dict:
        if rule_id not in self.rules:
            raise LookupError(f"RULE_NOT_FOUND: {rule_id}")
        return {**self.rules[rule_id].model_dump(by_alias=True), "rule_version": self.version}

    def listing(self, service: str | None = None) -> dict:
        return {"rules": [self.get(key) for key, rule in sorted(self.rules.items())
                          if service is None or rule.service in ("*", service)], "next_cursor": None}
