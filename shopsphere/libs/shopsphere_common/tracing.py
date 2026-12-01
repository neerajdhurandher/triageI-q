"""W3C trace context: accepted or created at the gateway, passed on every internal call."""

from __future__ import annotations

import re
import secrets
from contextvars import ContextVar
from dataclasses import dataclass, field

_TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


@dataclass
class RequestContext:
    trace_id: str
    span_id: str
    request_id: str
    parent_span_id: str | None = None
    user_ref: str | None = None
    fields: dict = field(default_factory=dict)


_current: ContextVar[RequestContext | None] = ContextVar("shopsphere_request", default=None)


def new_trace_id() -> str:
    return secrets.token_hex(16)


def new_span_id() -> str:
    return secrets.token_hex(8)


def start_request(traceparent: str | None, request_id: str | None) -> RequestContext:
    match = _TRACEPARENT.match((traceparent or "").strip().lower())
    if match and match.group(1) != "0" * 32:
        trace_id, parent = match.group(1), match.group(2)
    else:
        trace_id, parent = new_trace_id(), None
    ctx = RequestContext(
        trace_id=trace_id,
        span_id=new_span_id(),
        request_id=request_id or "req_" + secrets.token_hex(4),
        parent_span_id=parent,
    )
    _current.set(ctx)
    return ctx


def current() -> RequestContext | None:
    return _current.get()


def clear() -> None:
    _current.set(None)


def outbound_headers() -> tuple[dict[str, str], str | None]:
    """Headers for an outbound call plus the span id used for it."""
    ctx = current()
    if ctx is None:
        return {}, None
    span = new_span_id()
    return {"traceparent": f"00-{ctx.trace_id}-{span}-01", "X-Request-ID": ctx.request_id}, span
