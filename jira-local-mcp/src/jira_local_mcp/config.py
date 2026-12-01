import os
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, SecretStr


class Settings(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(default=8101, ge=1, le=65535)
    db: Path = Path("./var/jira-local.db")
    base_url: str = "http://127.0.0.1:8101"
    api_token: SecretStr | None = None
    mcp_token: SecretStr | None = None
    allow_writes: bool = False
    origins: tuple[str, ...] = ("http://127.0.0.1", "http://localhost")

    @classmethod
    def from_env(cls):
        variables = {
            "host": "JIRA_LOCAL_HOST", "port": "JIRA_LOCAL_PORT", "db": "JIRA_LOCAL_DB",
            "base_url": "JIRA_LOCAL_BASE_URL", "api_token": "JIRA_LOCAL_API_TOKEN",
            "mcp_token": "JIRA_MCP_TOKEN", "allow_writes": "JIRA_MCP_ALLOW_WRITES",
        }
        data: dict[str, object] = {field: os.environ[var] for field, var in variables.items() if os.environ.get(var)}
        if "JIRA_LOCAL_ALLOWED_ORIGINS" in os.environ:
            data["origins"] = tuple(s.strip() for s in os.environ["JIRA_LOCAL_ALLOWED_ORIGINS"].split(",") if s.strip())
        return cls.model_validate(data)

    @property
    def allowed_hosts(self) -> list[str]:
        hosts = {"localhost", "127.0.0.1", "[::1]", urlsplit(self.base_url).netloc}
        return sorted(hosts | {f"{h}:*" for h in ("localhost", "127.0.0.1", "[::1]")})
