from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def resolve_catalog_path(path: str) -> str:
    p = Path(path)
    if p.is_absolute() or p.exists():
        return str(p)
    candidate = ROOT / path
    return str(candidate if candidate.exists() else p)


@dataclass
class Settings:
    service: str
    instance_id: str = ""
    env: str = "demo"
    catalog_path: str = "catalog/services.yaml"
    humio_url: str = "http://humio-log-mcp:8102"
    humio_ingest_token: str | None = None
    humio_enabled: bool = True
    log_spool_dir: str = "./var/log-spool"
    log_stdout: bool = True
    chaos_enabled: bool = False
    admin_token: str | None = None
    jwt_signing_key: str | None = None
    data_dir: str = "./var/data"
    sim_seed: int = 42
    emit_fake_secrets: bool = False
    extra: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.instance_id:
            self.instance_id = f"{self.service}-1"
        self.catalog_path = resolve_catalog_path(self.catalog_path)

    @classmethod
    def from_env(cls, service: str | None = None) -> "Settings":
        e = os.environ
        service = service or e["SHOPSPHERE_SERVICE"]
        return cls(
            service=service,
            instance_id=e.get("SHOPSPHERE_INSTANCE_ID", ""),
            env=e.get("SHOPSPHERE_ENV", "demo"),
            catalog_path=e.get("SHOPSPHERE_CATALOG_PATH", "catalog/services.yaml"),
            humio_url=e.get("SHOPSPHERE_HUMIO_URL", "http://humio-log-mcp:8102"),
            humio_ingest_token=e.get("SHOPSPHERE_HUMIO_INGEST_TOKEN") or None,
            humio_enabled=_bool(e.get("SHOPSPHERE_HUMIO_ENABLED"), True),
            log_spool_dir=e.get("SHOPSPHERE_LOG_SPOOL_DIR", "./var/log-spool"),
            log_stdout=_bool(e.get("SHOPSPHERE_LOG_STDOUT"), True),
            chaos_enabled=_bool(e.get("SHOPSPHERE_CHAOS_ENABLED"), False),
            admin_token=e.get("SHOPSPHERE_ADMIN_TOKEN") or None,
            jwt_signing_key=e.get("SHOPSPHERE_JWT_SIGNING_KEY") or None,
            data_dir=e.get("SHOPSPHERE_DATA_DIR", "./var/data"),
            sim_seed=int(e.get("SIM_SEED", "42")),
            emit_fake_secrets=_bool(e.get("SHOPSPHERE_EMIT_FAKE_SECRETS"), False),
        )
