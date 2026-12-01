import asyncio
import re
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from .events import redact, utc
from .mcp_client import SourceError, connect


class Signature(BaseModel):
    kind: str | None = Field(alias="error.type")
    location: str | None = Field(alias="error.location")
    count: int = Field(alias="_count", gt=0)
    first_ms: int = Field(alias="min(@timestamp)", ge=0, le=253402300799999)


class Aggregates(BaseModel):
    rows: list[Signature]
    truncated: bool


class Episode(BaseModel):
    id: str = Field(pattern=r"^alt_[A-Za-z0-9]+$")
    name: str
    starts_at: AwareDatetime
    status: str


class Episodes(BaseModel):
    alerts: list[Episode]
    next_cursor: str | None


async def collect(source: Literal["humio", "beacon"], service: str, start: str, end: str) -> dict:
    try:
        async with asyncio.timeout(20), connect(source) as client:
            if source == "humio":
                query = (f"#service={service} level=ERROR | groupBy([error.type, error.location], "
                         "function=[count(), min(@timestamp)])")
                reply = await client.call_tool("humio_aggregate", {"query": query, "start": start, "end": end})
            else:
                reply = await client.call_tool("beacon_list_alerts", {"service": service, "since": start,
                                                                      "until": end, "limit": 20})
        if reply.is_error:
            raise SourceError(f"{source} rejected the evidence query")
        if source == "humio":
            groups = Aggregates.model_validate(reply.structured_content)
            rows = sorted(groups.rows, key=lambda g: (-g.count, g.first_ms, g.kind or "", g.location or ""))
            evidence = [{"t": utc(datetime.fromtimestamp(g.first_ms / 1000, UTC)), "ref": f"shopsphere/{service}",
                         "text": redact(f"{g.kind or 'Error'} at {g.location or 'unspecified location'}: {g.count} errors")}
                        for g in rows[:20]]
            partial = groups.truncated or len(rows) > 20
        else:
            page = Episodes.model_validate(reply.structured_content)
            evidence = [{"t": utc(a.starts_at), "ref": a.id, "text": redact(f"{a.name} ({a.status})")}
                        for a in page.alerts]
            partial = page.next_cursor is not None
        return {"status": "partial" if partial else "ok", "items": evidence}
    except (SourceError, ValidationError, TimeoutError) as exc:
        reason = str(exc) if isinstance(exc, SourceError) else type(exc).__name__
        return {"status": "failed", "error": reason, "items": []}


async def collect_window(service: str, onset: datetime, lookback: int) -> dict:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,80}", service):
        raise ValueError("invalid catalog service for evidence query")
    if onset.utcoffset() is None:
        raise ValueError("evidence onset requires a time zone")
    start, end = utc(onset - timedelta(minutes=lookback)), utc(onset + timedelta(minutes=15))
    humio, beacon = await asyncio.gather(collect("humio", service, start, end), collect("beacon", service, start, end))
    return {"service": service, "start": start, "end": end, "collected_at": utc(datetime.now(UTC)),
            "humio": humio, "beacon": beacon}
