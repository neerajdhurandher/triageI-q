from pathlib import Path
from typing import Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="HUMIO_", hide_input_in_errors=True)

    local_host: str = "127.0.0.1"
    local_port: int = Field(default=8102, ge=1, le=65535)
    local_db: Path = Path("./var/humio-local.db")
    retention_days: int = Field(default=8, gt=7)
    ingest_token: SecretStr
    query_token: SecretStr
    mcp_token: SecretStr | None = None
    allowed_origins: str = "http://127.0.0.1,http://localhost"
    max_scan_events: int = Field(default=2_000_000, ge=1)
    query_timeout_seconds: float = Field(default=10, gt=0, allow_inf_nan=False)
    redact_on_ingest: bool = False

    @model_validator(mode="after")
    def check_security(self) -> Self:
        tokens = [s.get_secret_value() for s in (self.ingest_token, self.query_token, self.mcp_token)
                  if s is not None]
        if any(not t.isascii() or not t.isprintable() or " " in t or not t for t in tokens):
            raise ValueError("bearer tokens must be nonempty printable ASCII without spaces")
        if len(set(tokens)) != len(tokens):
            raise ValueError("use distinct bearer tokens for each interface")
        if self.local_host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("this local demo requires a loopback host")
        if self.redact_on_ingest:
            raise ValueError("redaction is not implemented; use synthetic logs only")
        return self
