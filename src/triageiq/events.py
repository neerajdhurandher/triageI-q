import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

from .config import Catalog


def utc(dt: datetime) -> str:
    if dt.utcoffset() is None:
        raise ValueError("timestamp must include a timezone")
    return dt.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


_PRIVATE = re.compile(r"-----BEGIN [\w ]*PRIVATE KEY-----.*?(?:-----END [\w ]*PRIVATE KEY-----|\Z)", re.S)
_HEADER = re.compile(r"(?im)\b(?:authorization|proxy-authorization)\s*[:=]\s*[^\r\n]+")
_CREDENTIAL = re.compile(
    r"""(?ix)\b(?:password|passwd|secret|(?:api|access|refresh)[_-]?(?:key|token)|token)["']?\s*[:=]\s*"""
    r"""(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;}&]+)"""
)
_URI = re.compile(r"\b[\w+.-]+://[^/\s]+:[^/\s]*@[^\s]+")
_EMAIL = re.compile(r"[\w.+%-]+@[\w.-]+\.[a-zA-Z]{2,}")
_SLACK_WEBHOOK = re.compile(r"(?i)https://hooks\.slack\.com/services/[^\s<>\"']+")
_TOKEN = re.compile(r"(?i)\b(?:bearer\s+[^\s,;]+|gh[pousr]_[a-z0-9_]+|sk-[a-z0-9_-]{12,}|xox[baprs]-[\w-]+)")


def redact(text: str) -> str:
    for pattern in (_PRIVATE, _HEADER, _SLACK_WEBHOOK, _URI, _CREDENTIAL, _TOKEN, _EMAIL):
        text = pattern.sub("[REDACTED]", text)
    return text


def canonical(text: str) -> str:
    text = text.lower()
    for pattern, replacement in (
        (r"\b\d{4}-\d\d-\d\dt\d\d:\d\d:\d\d(?:\.\d+)?(?:z|[+-]\d\d:?\d\d)?\b", "<ts>"),
        (r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", "<uuid>"),
        (r"\b(?:\d{1,3}\.){3}\d{1,3}\b", "<ip>"), (r"\b0x[0-9a-f]+\b", "<hex>"),
        (r"(?<!\w)/(?:[\w.-]+/)*[\w.-]+", "<path>"), (r"\b\d+\b", "<num>"),
    ):
        text = re.sub(pattern, replacement, text)
    return " ".join(text.split())


Priority = Literal["Trivial", "Minor", "Major", "Critical", "Blocker"]


class Named(BaseModel):
    name: str


class PriorityField(BaseModel):
    name: Priority


class StatusCategory(BaseModel):
    key: Literal["done", "new", "indeterminate"]


class JiraStatus(BaseModel):
    statusCategory: StatusCategory


class JiraFields(BaseModel):
    summary: str = Field(min_length=1, max_length=4096)
    description: str | None = None
    components: list[Named] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    priority: PriorityField
    issuetype: Named
    status: JiraStatus
    updated: AwareDatetime


class JiraIssue(BaseModel):
    key: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,20}-[0-9]{1,16}$")
    fields: JiraFields


@dataclass(frozen=True)
class Event:
    id: str
    key: str
    service: str
    title: str
    body: str
    severity: Priority
    status: str
    occurred_at: str
    fingerprint: str
    normalized_text: str


def normalize(issue: JiraIssue, catalog: Catalog) -> Event:
    f = issue.fields
    service = catalog.resolve([c.name for c in f.components] + f.labels)
    ts = utc(f.updated)
    title = redact(f.summary)
    text = canonical(title)
    # Unmapped services have no trustworthy shared identity; don't merge different issues.
    scope = issue.key if service == "unknown" else service
    signature = "|".join((scope, f.issuetype.name.lower(), text))
    fingerprint = hashlib.sha1(signature.encode(), usedforsecurity=False).hexdigest()
    status = {"done": "resolved", "new": "open", "indeterminate": "acked"}[f.status.statusCategory.key]
    return Event(f"jira:{issue.key}:{ts}", issue.key, service, title, redact(f.description or "")[:2048],
                 f.priority.name, status, ts, fingerprint, text)


class Change(BaseModel):
    id: str = Field(pattern=r"^CHG-[0-9]{1,20}$")
    service: str
    summary: str
    occurred_at: AwareDatetime
