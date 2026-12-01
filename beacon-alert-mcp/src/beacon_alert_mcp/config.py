import os
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, Field, HttpUrl, SecretStr, TypeAdapter

Duration = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,5})[smh]$")]
Name = Annotated[str, Field(min_length=1, max_length=128)]


def seconds(duration: str) -> int:
    return int(duration[:-1]) * {"s": 1, "m": 60, "h": 3600}[duration[-1]]


class Settings(BaseModel):
    host: Literal["127.0.0.1", "localhost", "::1"] = "127.0.0.1"
    port: int = Field(default=8103, ge=1, le=65535)
    db: Path = Path("var/beacon.db")
    catalog_path: Path = Path("../shopsphere/catalog/services.yaml")
    rules_dir: Path = Path("rules")
    rule_pack: str = Field(default="legacy-noisy", pattern=r"^[a-zA-Z0-9_-]+$")
    scrape_interval: str = Field(default="15s", pattern=r"^[1-9][0-9]{0,5}[smh]$")
    mcp_token: SecretStr | None = None
    allowed_origins: tuple[str, ...] = ("http://127.0.0.1", "http://localhost")

    @classmethod
    def from_env(cls) -> "Settings":
        data: dict[str, object] = {}
        for field in cls.model_fields:
            value = os.getenv(f"BEACON_{field.upper()}")
            if value is not None:
                data[field] = (tuple(x.strip() for x in value.split(",") if x.strip())
                               if field == "allowed_origins" else value)
        return cls.model_validate(data)


class Instance(BaseModel):
    id: Name
    url: HttpUrl


class Service(BaseModel):
    name: Name
    instances: list[Instance]
    virtual: bool = False


class Target(BaseModel, frozen=True):
    service: str
    instance: str
    url: str


def load_targets(path: Path) -> list[Target]:
    services = TypeAdapter(list[Service]).validate_python(yaml.safe_load(path.read_bytes())["services"])
    targets = []
    seen = set()
    for service in services:
        if service.virtual:
            continue
        for entry in service.instances:
            url = entry.url
            if url.username or url.password or url.query or url.fragment or url.path not in ("", "/", None):
                raise ValueError(f"{path}: expected an HTTP origin for {entry.id}")
            key = (service.name, entry.id)
            if key in seen:
                raise ValueError(f"{path}: duplicate target {key}")
            seen.add(key)
            targets.append(Target(service=service.name, instance=entry.id, url=str(url).rstrip("/")))
    if not 1 <= len(targets) <= 256:
        raise ValueError(f"{path}: expected 1 to 256 physical instances")
    return targets
