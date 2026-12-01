from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints

PROJECTS = {
    "INC": ("Production Incidents", ("Incident",)),
    "SUP": ("Support Escalations", ("Support",)),
    "SHOP": ("ShopSphere Engineering", ("Bug", "Task", "Story")),
}
PRIORITIES = ("Blocker", "Critical", "Major", "Minor", "Trivial")
RESOLUTIONS = ("Fixed", "Duplicate", "Won't Fix", "Cannot Reproduce", "Auto-Closed")
TRANSITIONS = {
    "Open": ("In Progress", "Resolved"),
    "In Progress": ("Resolved",),
    "Resolved": ("Closed", "Reopened"),
    "Closed": ("Reopened",),
    "Reopened": ("In Progress", "Resolved"),
}
CATEGORIES = {
    "Open": "new", "Reopened": "new", "In Progress": "indeterminate",
    "Resolved": "done", "Closed": "done",
}
LinkType = Literal["Relates", "Duplicate", "Causes"]
Expand = Literal["changelog", "comments", "links"]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
Summary = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
Body = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16384)]
Names = Annotated[list[Name], Field(max_length=100)]


class JiraError(ValueError):
    def __init__(self, code: str, message: str, status: int = 400, field: str = ""):
        super().__init__(f"{code}: {message}")
        self.status = status
        self.field = field


def stamp(dt: datetime | None = None) -> str:
    dt = dt or datetime.now(UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "+0000")


class FieldInfo(BaseModel):
    id: str
    name: str
    type: str
    allowed_values: list[str] | None = None


FIELDS = [
    FieldInfo(id=f"customfield_{10101+i}", name=name, type=kind, allowed_values=values)
    for i, (name, kind, values) in enumerate((
        ("Root Cause Category", "select", ["BAD_DEPLOY", "CONFIG_CHANGE", "FEATURE_FLAG",
         "DB_MIGRATION", "UPSTREAM_DEPENDENCY", "THIRD_PARTY", "CAPACITY", "DATA_ISSUE",
         "INFRA", "UNKNOWN"]),
        ("Root Cause", "text", None), ("Root Cause Service", "text", None),
        ("Linked Change ID", "text", None), ("Source Alert ID", "text", None),
        ("Customer Impact", "select", ["none", "low", "medium", "high"]),
        ("Affected Customers", "number", None),
    ))
]
BY_ID = {f.id: f for f in FIELDS}


def normalize_custom(fields: dict[str, JsonValue]) -> dict[str, JsonValue]:
    result = {}
    for key, value in fields.items():
        spec = BY_ID.get(key)
        if not spec:
            raise JiraError("INVALID_FIELD", f"unknown custom field {key}", field=key)
        if spec.type == "select" and isinstance(value, dict) and value.keys() == {"value"}:
            value = value["value"]
        if value is not None:
            if spec.type == "number":
                valid = type(value) is int and 0 <= value <= 2**63 - 1
            else:
                valid = isinstance(value, str) and len(value) <= 16384
                if spec.allowed_values is not None:
                    valid = valid and value in spec.allowed_values
            if not valid:
                raise JiraError("INVALID_FIELD", f"invalid value for {key}", field=key)
        result[key] = value
    return result


class IssueInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project: Name
    issue_type: Name
    summary: Summary
    description: str = Field(default="", max_length=32768)
    priority: Name = "Major"
    components: Names = Field(default_factory=list)
    labels: Names = Field(default_factory=list)
    custom_fields: dict[str, JsonValue] = Field(default_factory=dict)


class Issue(BaseModel):
    id: str
    key: str
    self: str
    fields: dict[str, JsonValue]
    changelog: dict[str, JsonValue] | None = None


class Page(BaseModel):
    startAt: int
    maxResults: int
    total: int
    issues: list[Issue]
