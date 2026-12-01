import json
import math
import re
import uuid

from .domain import LogError, timestamp

MAX_BYTES = 5 * 1024 * 1024
MAX_EVENTS = 5000


def unpack(body: object) -> list:
    if not isinstance(body, list):
        raise LogError("INVALID_BATCH", "expected an array of event groups")
    total = 0
    for group in body:
        if not isinstance(group, dict) or not isinstance(group.get("events"), list):
            raise LogError("INVALID_BATCH", "each group must contain an events array")
        total += len(group["events"])
        if total > MAX_EVENTS:
            raise LogError("LIMIT_EXCEEDED", "maximum 5000 events per request", 413)
    return body


def string(data: dict, key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"missing or invalid {key}")
    value.encode("utf-8")
    return value


def normalize(tags: object, event: object) -> tuple:
    if not isinstance(tags, dict) or not isinstance(event, dict):
        raise ValueError("expected tags and event objects")
    repo, service, env = (string(tags, k) for k in ("repo", "service", "env"))
    if repo != "shopsphere":
        raise ValueError("unknown repository")
    ts = timestamp(event.get("timestamp"))
    attrs = event.get("attributes")
    if not isinstance(attrs, dict):
        raise ValueError("expected attributes object")
    if any(k.startswith(("#", "@")) for k in attrs):
        raise ValueError("tags and timestamp must be supplied outside attributes")
    for key in ("host", "version", "logger", "message", "level", "event.kind"):
        string(attrs, key)
    kind, level = attrs["event.kind"], attrs["level"]
    if kind not in {"request", "dependency", "config", "deploy", "app", "startup"}:
        raise ValueError("invalid event.kind")
    if level not in {"DEBUG", "INFO", "WARN", "ERROR", "FATAL"}:
        raise ValueError("invalid level")
    for key, width in (("trace_id", 32), ("span_id", 16)):
        if kind == "request" or key in attrs:
            if not re.fullmatch(rf"[a-fA-F0-9]{{{width}}}", string(attrs, key)):
                raise ValueError(f"invalid {key}")
    if kind in {"dependency", "request"}:
        duration = attrs.get("duration_ms")
        if type(duration) not in (int, float) or not 0 <= duration < math.inf:
            raise ValueError("missing or invalid duration_ms")
    if kind == "request":
        for key in ("request_id", "http.method", "http.route"):
            string(attrs, key)
        if type(attrs.get("http.status_code")) is not int:
            raise ValueError("missing or invalid http.status_code")
    if kind == "dependency":
        string(attrs, "dependency.name")
        if string(attrs, "dependency.outcome") not in {"success", "error", "timeout", "circuit_open"}:
            raise ValueError("invalid dependency.outcome")
    if kind in {"deploy", "config"}:
        for key in ("change.id", "change.kind"):
            string(attrs, key)
    if level in {"ERROR", "FATAL"}:
        for key in ("error.type", "error.message", "error.location"):
            string(attrs, key)
    if "error.stack" in attrs:
        stack = attrs["error.stack"]
        if not isinstance(stack, str):
            raise ValueError("invalid error.stack")
        attrs = {**attrs, "error.stack": stack.encode()[:2048].decode(errors="ignore")}
    event_id = string(attrs, "event_id") if "event_id" in attrs else uuid.uuid4().hex
    encoded = json.dumps(attrs, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    encoded.encode("utf-8")
    raw = event.get("rawstring", encoded)
    if not isinstance(raw, str):
        raise ValueError("invalid rawstring")
    raw.encode("utf-8")
    return event_id, ts, repo, service, env, encoded, raw
