# humio-log-mcp — Technical Documentation

> A local log store that imitates the parts of Humio (now CrowdStrike Falcon LogScale) that TriageIQ needs. ShopSphere services ship structured logs to it. TriageIQ, beacon-alert-mcp and GitHub Copilot agent mode query them through an MCP server, using a subset of the CrowdStrike Query Language (CQL).

| | |
|---|---|
| **Status** | Draft v0.1 (design) |
| **Used by** | ShopSphere services (log shipping), TriageIQ (RCA log collector, ranking signals), beacon-alert-mcp (log-based alert rules), Copilot agent mode |
| **Proposed stack** | Python 3.11+, official MCP Python SDK v2 (`MCPServer`), FastAPI, SQLite with FTS5, Pydantic |
| **Default address** | MCP `http://127.0.0.1:8102/mcp`, ingest `http://127.0.0.1:8102/api/v1/ingest/humio-structured`, query `http://127.0.0.1:8102/api/v1/repositories/{repo}/query` |
| **Related docs** | [TriageIQ](TriageIQ-Technical-Documentation.md), [jira-local-mcp](Jira-Local-MCP-Technical-Documentation.md), [beacon-alert-mcp](Beacon-Alert-MCP-Technical-Documentation.md), [ShopSphere](ShopSphere-Ecommerce-Technical-Documentation.md) |

---

## Table of Contents

1. [Purpose and Scope](#1-purpose-and-scope)
2. [Position in the Demo Ecosystem](#2-position-in-the-demo-ecosystem)
3. [Runtime and Technology](#3-runtime-and-technology)
4. [Log Event Schema](#4-log-event-schema)
5. [Ingestion API](#5-ingestion-api)
6. [Storage and Retention](#6-storage-and-retention)
7. [Query Language Subset](#7-query-language-subset)
8. [MCP Interface](#8-mcp-interface)
9. [REST Query API](#9-rest-query-api)
10. [How TriageIQ Uses It](#10-how-triageiq-uses-it)
11. [Seed Data](#11-seed-data)
12. [Configuration](#12-configuration)
13. [Security](#13-security)
14. [Performance Limits](#14-performance-limits)
15. [Testing](#15-testing)
16. [Repository Structure](#16-repository-structure)
17. [Acceptance Criteria](#17-acceptance-criteria)

---

## 1. Purpose and Scope

TriageIQ's RCA engine needs logs around an incident: error signatures, when each one first appeared, error-rate changes and requests that crossed several services. `humio-log-mcp` stores ShopSphere's structured logs locally and answers those questions without a real LogScale cluster.

### Goals
- Ingest structured JSON logs from ShopSphere using a payload shape modeled on LogScale structured ingest.
- Query logs by time range, tags, fields and free text with a practical CQL subset.
- Support aggregations needed for RCA: counts, `groupBy`, first and last seen, time charts and top values.
- Expose MCP tools for TriageIQ and Copilot agent mode.
- Provide trace lookup across services and surrounding log context for an event.

### Non-goals
- Full CQL or LogScale API compatibility, live (streaming) queries, dashboards, parsers or alerts.
- High-volume production log storage.
- Real logs or personal data.

---

## 2. Position in the Demo Ecosystem

```mermaid
flowchart LR
  SS[ShopSphere services] -- POST humio-structured --> H[(humio-log-mcp)]
  OPS[shopsphere-ops] -- deploy and config events --> H
  B[beacon-alert-mcp] -- REST query: log_count rules --> H
  TIQ[TriageIQ] -- MCP: aggregate, search, trace, context --> H
  COP[Copilot agent mode] -- MCP read tools --> H
```

Deploy and config changes are logged as normal application events, as real systems would log them. Fault injection is **never** logged here, so the RCA has to infer causes from symptoms (see [ShopSphere §8.4](ShopSphere-Ecommerce-Technical-Documentation.md#84-no-ground-truth-leakage)).

---

## 3. Runtime and Technology

| Item | Choice |
|---|---|
| Language | Python 3.11+ |
| MCP | Official MCP Python SDK v2 (`from mcp.server import MCPServer`), MCP specification revision 2026-07-28. SDK v2 also serves older clients. |
| Transport | Streamable HTTP at `/mcp` |
| HTTP | FastAPI, with the MCP app mounted in the same ASGI app |
| Storage | SQLite (WAL) with an FTS5 index on `message` and `@rawstring` |
| Port | `8102` |
| Repository | One logical repository, `shopsphere`. The design allows more. |

---

## 4. Log Event Schema

ShopSphere services emit one JSON object per log event. Field names use dotted paths.

| Field | Type | Required | Notes |
|---|---|---|---|
| `@timestamp` | ISO-8601 or epoch ms | yes | Stored as UTC epoch milliseconds |
| `#repo` | tag | yes | `shopsphere` |
| `#service` | tag | yes | Canonical service name, for example `payments-service` |
| `#env` | tag | yes | `demo` |
| `host` | string | yes | Instance, for example `payments-service-2` |
| `version` | string | yes | Running service version, for example `2.14.0` |
| `level` | `DEBUG` \| `INFO` \| `WARN` \| `ERROR` \| `FATAL` | yes | |
| `logger` | string | yes | Module or logger name |
| `message` | string | yes | Human-readable message |
| `event.kind` | `request` \| `app` \| `dependency` \| `deploy` \| `config` \| `startup` | yes | |
| `trace_id` | 32 hex chars | for request work | W3C trace context |
| `span_id` | 16 hex chars | for request work | |
| `request_id` | string | for requests | |
| `http.method`, `http.route`, `http.status_code` | string, string, int | for `request` | Route template, not the raw URL |
| `duration_ms` | number | for `request` and `dependency` | |
| `dependency.name` | string | for `dependency` | For example `inventory-service` or `external-psp` |
| `dependency.outcome` | `success` \| `error` \| `timeout` \| `circuit_open` | for `dependency` | |
| `error.type` | string | for errors | For example `TypeError`, `TimeoutError` |
| `error.message` | string | for errors | |
| `error.location` | string | for errors | Stable synthetic code location, for example `payments/tokenizer.py:tokenize_card` |
| `error.stack` | string | optional | Truncated to 2 KB |
| `order_id`, `cart_id`, `product_id` | string | optional | Synthetic IDs |
| `user_ref` | string | optional | Hashed synthetic user ID, never a name or email address |
| `change.id`, `change.kind` | string | for `deploy` and `config` | Matches the ShopSphere change feed, for example `CHG-000123` |

**Example:**

```json
{
  "@timestamp": "2026-12-01T07:40:48.112Z",
  "host": "payments-service-2",
  "version": "2.14.0",
  "level": "ERROR",
  "logger": "payments.tokenizer",
  "message": "Card tokenization failed for order ord_7Q2M",
  "event.kind": "app",
  "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
  "span_id": "00f067aa0ba902b7",
  "request_id": "req_01JDX7P2",
  "error.type": "TypeError",
  "error.message": "'NoneType' object is not subscriptable",
  "error.location": "payments/tokenizer.py:tokenize_card",
  "order_id": "ord_7Q2M"
}
```

`error.type` + `error.location` give a stable, server-side grouping key. TriageIQ still templates `error.message` itself to build its final error signature.

---

## 5. Ingestion API

### 5.1 Structured ingest

`POST /api/v1/ingest/humio-structured`

The body is an array of `{ tags, events[] }` groups. Each event has `timestamp`, `attributes` and an optional `rawstring`. This is modeled on LogScale's structured ingest format. Compatibility with real LogScale clients is not guaranteed.

```json
[
  {
    "tags": { "repo": "shopsphere", "service": "payments-service", "env": "demo" },
    "events": [
      {
        "timestamp": "2026-12-01T07:40:48.112Z",
        "attributes": {
          "host": "payments-service-2",
          "version": "2.14.0",
          "level": "ERROR",
          "message": "Card tokenization failed for order ord_7Q2M",
          "event.kind": "app",
          "error.type": "TypeError",
          "error.location": "payments/tokenizer.py:tokenize_card"
        }
      }
    ]
  }
]
```

| Behavior | Detail |
|---|---|
| Authentication | `Authorization: Bearer <HUMIO_INGEST_TOKEN>` |
| Batch limits | Up to 5,000 events or 5 MB per request |
| Validation | Missing required fields are rejected per event. Valid events in the same batch are accepted. |
| Response | `{ "accepted": 4998, "rejected": 2, "errors": [{ "index": 17, "reason": "missing level" }] }` |
| `@rawstring` | Uses `rawstring` when provided, otherwise the JSON form of the attributes |
| Idempotency | Optional `event_id` attribute. Duplicate IDs are ignored. |
| Redaction | Off by default (`HUMIO_REDACT_ON_INGEST=false`). TriageIQ's own redaction is tested with clearly fake secrets in demo logs. |

### 5.2 Shipping from ShopSphere

ShopSphere's shared logging library batches events every second or every 500 events, retries with backoff, and writes to a local JSON Lines spool file if humio-log-mcp is unavailable. A spool replayer sends them later. See [ShopSphere §7.1](ShopSphere-Ecommerce-Technical-Documentation.md#71-logs).

---

## 6. Storage and Retention

| Table | Purpose |
|---|---|
| `events` | `id`, `ts_ms`, `repo`, `service`, `env`, `host`, `version`, `level`, `event_kind`, `trace_id`, `error_type`, `error_location`, `message`, `rawstring`, `attrs_json` |
| `events_fts` | FTS5 index over `message` and `rawstring` |
| `field_catalog` | Known field names, types and first and last seen, for `humio_list_fields` |
| `ingest_stats` | Accepted and rejected counts per service and minute |

- Indexes cover `(repo, ts_ms)`, `(service, ts_ms)`, `(level, ts_ms)`, `trace_id`, and `(error_type, error_location, ts_ms)`.
- Other fields are read from `attrs_json` with SQLite JSON functions.
- **Default retention is 8 days.** This must stay longer than TriageIQ's 7-day first-seen baseline.
- A background job deletes expired data in batches.

---

## 7. Query Language Subset

The parser turns a query into an AST. Filters on time, tags, indexed fields and free text are compiled to parameterized SQL. Other filters and pipeline functions run in Python over a streamed result, with limits from §14.

### 7.1 Filters

| Feature | Examples |
|---|---|
| Tag filter | `#service=payments-service` |
| Field equality and inequality | `level=ERROR`, `level!=INFO` |
| Numeric comparison | `http.status_code>=500`, `duration_ms>2000` |
| Wildcards | `error.message=*timeout*` |
| Regex | `message=/connection (reset\|refused)/i` |
| Free text | `"connection refused"` |
| `in()` | `in(field=level, values=[ERROR, FATAL])` |
| Boolean | `and`, `or`, `not`, `!`, parentheses. Adjacent filters are implicitly `and`. |

### 7.2 Pipeline functions

| Function | Example |
|---|---|
| `count()` | `level=ERROR \| count()` |
| `groupBy()` | `groupBy([error.type, error.location], function=[count(), min(@timestamp), max(@timestamp)])` |
| `timeChart()` | `timeChart(span=1m, function=count())` |
| `top()` | `top(error.type, limit=10)` |
| `sort()` | `sort(_count, order=desc, limit=20)` |
| `head()` / `tail()` | `head(100)` |
| `select()` | `select([@timestamp, host, message])` |
| `avg()`, `max()`, `min()`, `percentile()` | `groupBy(host, function=percentile(field=duration_ms, percentiles=[95]))` |

Unsupported functions return `UNSUPPORTED_QUERY` with the function name. Results are approximations of real CQL behavior, so query output may differ from LogScale in edge cases.

### 7.3 Time ranges

`start` and `end` accept ISO-8601 timestamps, epoch milliseconds, `now`, or relative values such as `15m`, `2h`, `7d`. Relative values are measured back from now. The maximum range is 8 days.

---

## 8. MCP Interface

### 8.1 Conventions
- Tool names are prefixed with `humio_`.
- All tools are read-only (`readOnlyHint: true`).
- Tools return structured content plus a short text summary.
- Every result includes `truncated`, `scanned_events` and `duration_ms`, so callers know when an answer is partial.
- Tools are listed in a deterministic order.

### 8.2 Tools

| Tool | Inputs | Output |
|---|---|---|
| `humio_search_events` | `query`, `start`, `end`, `repository="shopsphere"`, `limit=200` (max 1,000), `order="asc"` | `{ events[], truncated, scanned_events, duration_ms }` |
| `humio_aggregate` | `query` (must end in an aggregate function), `start`, `end`, `repository` | `{ columns[], rows[], truncated, … }` |
| `humio_timechart` | `query`, `start`, `end`, `span="1m"`, `function="count()"`, `series_field?` | `{ buckets[]: { t, series: { name: value } } }` |
| `humio_get_event` | `event_id` | Event |
| `humio_get_context` | `event_id`, `before=20`, `after=20`, `same="host"` (`host` \| `service` \| `trace`) | Surrounding events in time order |
| `humio_get_trace` | `trace_id`, `start?`, `end?` | All events for the trace, ordered, with services and the first error |
| `humio_list_fields` | `start`, `end`, `service?` | `{ fields[]: { name, type, example } }` |
| `humio_list_repositories` | none | `{ repositories[] }` |

### 8.3 Resources

| URI | Content |
|---|---|
| `humio://repositories` | Repository list |
| `humio://repository/{name}/schema` | Field catalog for the repository |
| `humio://event/{id}` | One event |

### 8.4 Error codes

| Code | Meaning |
|---|---|
| `INVALID_QUERY` | Parse error, with position |
| `UNSUPPORTED_QUERY` | Valid syntax that the subset does not support |
| `INVALID_TIME_RANGE` | Bad time value, `start` after `end`, or range over 8 days |
| `QUERY_TIMEOUT` | Query exceeded its time budget. Narrow the range or filters. |
| `LIMIT_EXCEEDED` | Too many events scanned or requested |
| `NOT_FOUND` | Unknown event, trace or repository |

---

## 9. REST Query API

`POST /api/v1/repositories/{repo}/query` is modeled on LogScale's simple search request. beacon-alert-mcp uses it for `log_count` rules.

```http
POST /api/v1/repositories/shopsphere/query
Authorization: Bearer <HUMIO_QUERY_TOKEN>
Content-Type: application/json

{
  "queryString": "#service=payments-service level=ERROR | count()",
  "start": "5m",
  "end": "now",
  "isLive": false
}
```

```json
{ "columns": ["_count"], "rows": [{ "_count": 412 }], "truncated": false, "scanned_events": 9120, "duration_ms": 38 }
```

`isLive: true` is not supported and returns HTTP 400.

Other endpoints:

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Liveness, database size, ingest rate, oldest retained event |
| `POST` | `/admin/seed` | Load the log part of a seed bundle (admin only) |
| `POST` | `/admin/reset` | Clear stored events (admin only) |

---

## 10. How TriageIQ Uses It

| TriageIQ need | Example call |
|---|---|
| Error signatures in the incident window | `humio_aggregate`: `#service=payments-service level=ERROR \| groupBy([error.type, error.location], function=[count(), min(@timestamp)])`, from `t0-60m` to `t0+15m` |
| First-seen check against a 7-day baseline | Same `groupBy` from `t0-7d` to `t0-60m`. A signature that is absent from the baseline and appears just before `t0` is "new". |
| Error-rate change | `humio_timechart` with `level=ERROR`, `span=1m`, from `t0-2h` to `t0+15m` |
| Upstream failure ordering | `humio_aggregate`: `event.kind=dependency dependency.outcome!=success \| groupBy([#service, dependency.name], function=[count(), min(@timestamp)])` |
| Evidence excerpts | `humio_search_events` for the first matching errors, then `humio_get_context` |
| Cross-service path | `humio_get_trace` for a sample failed request |
| Deploys and config changes in logs | `event.kind=deploy or event.kind=config` (cross-check with the ShopSphere change feed) |

TriageIQ redacts all returned log text before storing it or sending it to any model.

---

## 11. Seed Data

The ShopSphere history generator writes `humio/events.jsonl.gz` as part of a seed bundle (see [ShopSphere §10](ShopSphere-Ecommerce-Technical-Documentation.md#10-history-and-seed-generator)).

| Data | Rule |
|---|---|
| ERROR, FATAL and WARN events | Kept in full for the last 8 days. First-seen detection depends on this. |
| INFO request events | Sampled (default 2%) to keep the database small |
| Incident windows | Full detail around each historical incident in the retention window |
| Deploy and config events | Kept in full and consistent with the change feed and Jira linked changes |
| Fake secrets for redaction tests | A few clearly fake patterns, for example `sk_test_FAKE_…`, marked in the bundle manifest |

Time anchoring and the `--seed` option behave the same as in the other supporting apps.

---

## 12. Configuration

| Variable | Default | Purpose |
|---|---|---|
| `HUMIO_LOCAL_HOST` | `127.0.0.1` | Bind address |
| `HUMIO_LOCAL_PORT` | `8102` | Port |
| `HUMIO_LOCAL_DB` | `./var/humio-local.db` | SQLite path |
| `HUMIO_RETENTION_DAYS` | `8` | Must be greater than 7 |
| `HUMIO_INGEST_TOKEN` | none (required) | Bearer token for ingest |
| `HUMIO_QUERY_TOKEN` | none (required for REST query) | Bearer token for REST queries |
| `HUMIO_MCP_TOKEN` | none | Optional bearer token for the local MCP endpoint |
| `HUMIO_REDACT_ON_INGEST` | `false` | Redact known secret patterns at ingest |
| `HUMIO_MAX_SCAN_EVENTS` | `2000000` | Per-query scan limit |
| `HUMIO_QUERY_TIMEOUT_SECONDS` | `10` | Per-query time budget |
| `HUMIO_ADMIN_ENABLED` | `false` | Enables `/admin/*` |
| `HUMIO_ADMIN_TOKEN` | none | Required for `/admin/*` |
| `HUMIO_ALLOWED_ORIGINS` | `http://127.0.0.1,http://localhost` | Allowed `Origin` values |

---

## 13. Security

| Area | Control |
|---|---|
| Data | Synthetic logs only. No real personal data or real secrets. Fake secrets are clearly marked. |
| Network | Bind to `127.0.0.1`. In Docker Compose, publish ports to `127.0.0.1` only. |
| DNS rebinding | Validate `Origin` on Streamable HTTP with the SDK's transport security options. |
| Authentication | Separate ingest, query and admin tokens. The optional MCP bearer token is a local-demo simplification. |
| Read-only MCP | No MCP tool can modify or delete logs. |
| Injection | Query AST compiled to parameterized SQL. Regexes have length limits and timeouts. |
| Resource abuse | Scan, result and time limits on every query. Request body size limits on ingest. |

---

## 14. Performance Limits

| Limit | Default |
|---|---|
| Max time range | 8 days |
| Max scanned events per query | 2,000,000 |
| Max returned events | 1,000 |
| Max aggregate rows | 10,000 |
| Query timeout | 10 seconds |
| Target ingest rate | 1,000 events per second on a laptop |
| Target query latency | p95 under 2 seconds for TriageIQ's §10 queries on seeded data |

When a limit is reached, the result is returned with `truncated: true` where possible, otherwise an error code is returned.

---

## 15. Testing

| Level | Coverage |
|---|---|
| Unit | Query lexer and parser, time parsing, filter compilation, each pipeline function |
| Golden | A fixed event set produces expected results for every query in §10 |
| Property-based | Random valid queries do not crash. Filters with and without SQL push-down return the same results. |
| MCP contract | In-memory SDK client: tool list, deterministic order, schemas, error codes, `truncated` behavior |
| Ingest | Partial batch acceptance, duplicate `event_id` handling, token checks |
| Retention | Expired events deleted and the first-seen baseline remains available |
| Security | Invalid tokens and `Origin` rejected. Long or pathological regexes rejected. |

---

## 16. Repository Structure

```
humio-log-mcp/
├── README.md
├── pyproject.toml
├── src/humio_log_mcp/
│   ├── app.py              # FastAPI app; mounts MCP at /mcp
│   ├── mcp_server.py       # MCPServer tools and resources
│   ├── ingest.py           # structured ingest endpoint
│   ├── query/              # lexer.py, parser.py, planner.py, functions.py
│   ├── store/              # schema.sql, repository.py, retention.py
│   ├── rest.py             # /api/v1/repositories/{repo}/query, admin, health
│   └── seed.py
└── tests/
    ├── unit/
    ├── golden/
    ├── contract/
    └── security/
```

---

## 17. Acceptance Criteria

- [ ] ShopSphere services can ship logs and see them in `humio_search_events` within 5 seconds.
- [ ] All TriageIQ queries in §10 return correct results on a seeded bundle.
- [ ] `humio_get_trace` returns a complete cross-service request path for a sample checkout.
- [ ] Beacon `log_count` rules can query the REST API.
- [ ] Limits produce `truncated` results or clear errors instead of hanging.
- [ ] The server works from Copilot agent mode through `.vscode/mcp.json`.
