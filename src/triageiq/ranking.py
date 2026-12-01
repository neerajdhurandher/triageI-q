import math
from datetime import datetime
from sqlite3 import Row
from typing import TypedDict

from .config import Rules


SEVERITY = {"Blocker": 1.0, "Critical": 0.85, "Major": 0.60, "Minor": 0.30, "Trivial": 0.10}


class Signal(TypedDict):
    value: float
    weight: float
    contribution: float
    why: str


class Score(TypedDict):
    score: float
    classification: str
    rule_version: str
    signals: dict[str, Signal]
    overrides: list[str]


def proximity(onset: str, occurred_at: str, tau: int) -> float:
    minutes = (datetime.fromisoformat(onset) - datetime.fromisoformat(occurred_at)).total_seconds() / 60
    return math.exp(-minutes / tau) if minutes >= 0 else 0


def rank(rules: Rules, severity: str, tier: int | str | None, dependents: int, rate: int,
         baseline: float, support_tickets: int, change_signal: float, change_ref: str | None,
         same_service_change: bool) -> Score:
    z = rate / max(1, baseline)
    blast = min(1, (0.8, 0.6, 0.4, 0.2)[tier] + 0.05 * min(10, dependents)) if isinstance(tier, int) else 0
    values = {
        "severity": (SEVERITY[severity], f"Maximum Jira priority: {severity}"),
        "blast_radius": (blast, f"Tier: {tier if tier is not None else 'unknown'}; {dependents} dependents"),
        "velocity": (min(1, math.log1p(z) / math.log(21)), f"{rate} events in 15m; prior-day mean {baseline:.2f}"),
        "impact": (min(1, support_tickets / 10), f"{support_tickets} distinct SUP tickets; no SLO feed"),
        "recurrence": (0.0, "History matcher not connected; no contribution"),
        "change_proximity": (change_signal, f"Pre-onset change: {change_ref}" if change_ref else "No change evidence"),
    }
    signals: dict[str, Signal] = {}
    total = sum(v * rules.weights[k] * 100 for k, (v, _) in values.items())
    for k, (value, why) in values.items():
        weight = rules.weights[k]
        signals[k] = Signal(value=round(value, 4), weight=weight, contribution=round(100 * value * weight, 3), why=why)
    levels = ["Noise", "Normal", "High", "Critical", "Blocker"]
    level = max((i for i in range(1, len(levels)) if total >= rules.thresholds[levels[i]]), default=0)
    overrides = []
    if tier in (0, 1) and severity in ("Critical", "Blocker"):
        overrides.append("Critical/Blocker on a tier 0/1 service: at least High")
    if z >= rules.spike_multiplier:
        overrides.append("Velocity spike: at least High")
    if same_service_change:
        overrides.append("Recent same-service change: at least High")
    if overrides:
        level = max(2, level)
    if tier == 0 and severity == "Blocker":
        level = max(3, level)
        overrides.append("Jira Blocker on tier 0: at least Critical")
    return Score(score=round(total, 3), classification=levels[level], rule_version=rules.rule_version,
                 signals=signals, overrides=overrides)


def build_report(cluster_id: str, service: str, owner: str, onset: str, members: list[Row],
                 changes: list[Row], rules: Rules, mode: str, generated_at: str) -> dict:
    timeline = [{"t": m["occurred_at"], "kind": "jira", "ref": m["key"], "text": m["title"]} for m in members]
    hypotheses = []
    for change in changes:
        temporal = proximity(onset, change["occurred_at"], rules.change_tau_minutes)
        path = 1.0 if change["service"] == service else 0.8
        score = 0.30 * temporal + 0.20 * path + 0.10 / 3
        hypotheses.append({
            "type": "CHANGE", "title": change["summary"], "score": round(score, 4), "confidence": "Low",
            "factors": {"temporal": round(temporal, 4), "dependency_path": path, "corroboration": round(1/3, 4),
                        "log_first_seen": 0, "historical": 0},
            "evidence": [{"kind": "change", "ref": change["id"], "excerpt": change["summary"]}],
        })
        timeline.append({"t": change["occurred_at"], "kind": "change", "ref": change["id"], "text": change["summary"]})
    hypotheses.sort(key=lambda h: (-h["score"], h["evidence"][0]["ref"]))
    for i, hypothesis in enumerate(hypotheses, 1):
        hypothesis["rank"] = i
    return {
        "cluster_id": cluster_id, "status": "partial", "generated_at": generated_at, "likely_owner": owner,
        "collector_status": {"jira": "snapshot", "change": "fixture" if mode == "demo" else "not_connected",
                             "log": "not_connected", "history": "not_connected", "dependency": "catalog_only"},
        "timeline": sorted(timeline, key=lambda row: (row["t"], row["ref"])), "hypotheses": hypotheses,
        "suggested_actions": ([f"Compare {hypotheses[0]['evidence'][0]['ref']} with the first failing request."]
                              if hypotheses else ["Collect change history and error logs around onset."]),
        "caveats": ["Timing alone does not establish cause. No independent log or historical corroboration."],
    }
