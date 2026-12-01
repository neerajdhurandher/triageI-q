from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from shopsphere_common.settings import ROOT


@dataclass
class OpsConfig:
    public_url: str = "http://127.0.0.1:8090"
    deploy_step_seconds: float = 20.0
    time_scale: float = 1.0
    webhook_urls: list[str] = field(default_factory=list)
    webhook_secret: str | None = None
    jira_url: str = "http://jira-local-mcp:8101"
    jira_token: str | None = None
    beacon_url: str = "http://beacon-alert-mcp:8103"
    beacon_token: str | None = None
    traffic_rps: float = 15.0
    fault_profiles_dir: Path = ROOT / "fault_profiles"
    scenarios_dir: Path = ROOT / "scenarios"

    @classmethod
    def from_env(cls) -> "OpsConfig":
        e = os.environ
        return cls(
            public_url=e.get("SHOPSPHERE_OPS_PUBLIC_URL", cls.public_url),
            deploy_step_seconds=float(e.get("SHOPSPHERE_DEPLOY_STEP_SECONDS", cls.deploy_step_seconds)),
            time_scale=max(0.001, float(e.get("SHOPSPHERE_TIME_SCALE", 1) or 1)),
            webhook_urls=[u.strip() for u in e.get("SHOPSPHERE_WEBHOOK_URLS", "").split(",") if u.strip()],
            webhook_secret=e.get("SHOPSPHERE_WEBHOOK_SECRET") or None,
            jira_url=e.get("SHOPSPHERE_JIRA_URL", cls.jira_url),
            jira_token=e.get("SHOPSPHERE_JIRA_TOKEN") or None,
            beacon_url=e.get("SHOPSPHERE_BEACON_URL", cls.beacon_url),
            beacon_token=e.get("SHOPSPHERE_BEACON_TOKEN") or None,
            traffic_rps=float(e.get("TRAFFIC_RPS", cls.traffic_rps)),
            fault_profiles_dir=Path(e.get("SHOPSPHERE_FAULT_PROFILES_DIR", ROOT / "fault_profiles")),
            scenarios_dir=Path(e.get("SHOPSPHERE_SCENARIOS_DIR", ROOT / "scenarios")),
        )
