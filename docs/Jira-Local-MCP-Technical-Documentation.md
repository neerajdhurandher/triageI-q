# jira-local-mcp — Technical Documentation

> A local, self-contained stand-in for Jira. It stores synthetic tickets for the ShopSphere demo and exposes them to TriageIQ, and to GitHub Copilot agent mode, through an MCP server. A small Jira-like REST API lets other demo apps create and update tickets.

| | |
|---|---|
| **Status** | Draft v0.1 (design) |
| **Used by** | TriageIQ (ingestion, RCA Jira and history collectors, write-back), beacon-alert-mcp (auto-tickets), ShopSphere scenario runner (support tickets) |
| **Proposed stack** | Python 3.11+, official MCP Python SDK v2 (`MCPServer`), FastAPI, SQLite, Pydantic |
| **Default address** | MCP `http://127.0.0.1:8101/mcp`, REST `http://127.0.0.1:8101/rest/api/2`, browse `http://127.0.0.1:8101/browse/{key}` |
| **Related docs** | [TriageIQ](TriageIQ-Technical-Documentation.md), [humio-log-mcp](Humio-Log-MCP-Technical-Documentation.md), [beacon-alert-mcp](Beacon-Alert-MCP-Technical-Documentation.md), [ShopSphere](ShopSphere-Ecommerce-Technical-Documentation.md) |

---

## Table of Contents

1. [Purpose and Scope](#1-purpose-and-scope)
2. [Position in the Demo Ecosystem](#2-position-in-the-demo-ecosystem)
3. [Runtime and Technology](#3-runtime-and-technology)
4. [Data Model](#4-data-model)
5. [Workflow and Status Model](#5-workflow-and-status-model)
6. [MCP Interface](#6-mcp-interface)
7. [JQL Subset](#7-jql-subset)
8. [REST API (Jira-like subset)](#8-rest-api-jira-like-subset)
9. [Outbound Webhooks](#9-outbound-webhooks)
10. [Seed Data and History](#10-seed-data-and-history)
11. [Configuration](#11-configuration)
12. [Security](#12-security)
13. [Client Configuration](#13-client-configuration)
14. [Testing](#14-testing)
15. [Repository Structure](#15-repository-structure)
16. [Acceptance Criteria](#16-acceptance-criteria)
17. [Moving to Real Jira Later](#17-moving-to-real-jira-later)

---

## 1. Purpose and Scope

TriageIQ needs Jira data: incoming issues, comments, status history, linked issues and resolved incidents with documented root causes. A real Jira instance is not available or not appropriate for a demo, so `jira-local-mcp` provides a realistic, fully synthetic replacement.

### Goals
- Serve Jira-shaped issues (fields, comments, links, changelog) for the ShopSphere demo.
- Expose read tools over MCP for TriageIQ and Copilot agent mode.
- Accept ticket creation and updates from beacon-alert-mcp and the ShopSphere scenario runner.
- Emit Jira-style webhooks so TriageIQ ingests new and updated issues in near real time.
- Hold 90 days of synthetic history with root-cause fields, so TriageIQ can match past incidents and run backtests.

### Non-goals
- Full Jira REST API compatibility.
- Jira permissions, schemes, boards, sprints, Atlassian Document Format (ADF) or attachments.
- Production use, multi-user authentication or real customer data.

---

## 2. Position in the Demo Ecosystem

```mermaid
flowchart LR
  BEACON[beacon-alert-mcp] -- REST: create auto-tickets --> JIRA[(jira-local-mcp)]
  OPS[ShopSphere scenario runner] -- REST: create support tickets, transitions --> JIRA
  JIRA -- webhook: jira:issue_created/updated --> TIQ[TriageIQ]
  TIQ -- MCP: search, get issue, changelog --> JIRA
  TIQ -- MCP: add comment and label, opt-in --> JIRA
  COP[Copilot agent mode] -- MCP: read tools --> JIRA
```

| Consumer | Interface | Purpose |
|---|---|---|
| TriageIQ ingestion | Webhook in, MCP `jira_search_issues` polling as fallback | New and updated issues |
| TriageIQ RCA | MCP `jira_get_issue`, `jira_search_issues` | Ticket details, comments, links, resolved incident history |
| TriageIQ write-back | MCP `jira_add_comment`, `jira_add_labels` | Post RCA summary (opt-in) |
| beacon-alert-mcp | REST `POST /rest/api/2/issue` | Auto-create incident tickets for some alert rules |
| ShopSphere scenario runner | REST | Simulate support escalations, human transitions and comments |
| Developers | MCP via Copilot agent mode, `/browse/{key}` | Explore tickets during development and demos |

---

## 3. Runtime and Technology

| Item | Choice |
|---|---|
| Language | Python 3.11+ |
| MCP | Official MCP Python SDK v2 (`pip install "mcp[cli]"`, `from mcp.server import MCPServer`). The current MCP specification revision is **2026-07-28**; SDK v2 also serves older (2025-era) clients. |
| Transport | Streamable HTTP at `/mcp`. stdio is also supported for single-client local use, but HTTP is the default because several clients share one data store. |
| HTTP framework | FastAPI. The MCP app is mounted in the same ASGI app (see the SDK guide *Add to an existing app*, including lifespan wiring). |
| Storage | SQLite (WAL mode). One file, default `./var/jira-local.db`. |
| Search | Parameterized SQL plus SQLite FTS5 for `text ~` queries. |
| Port | `8101` |

Version pins (`mcp[cli]>=2,<3`, FastAPI, Pydantic v2) are set in `pyproject.toml` when the project is scaffolded. Re-check the SDK documentation at that time, because MCP and the SDK are evolving.

---

## 4. Data Model

### 4.1 Projects

| Key | Name | Issue types | Created by |
|---|---|---|---|
| `INC` | Production Incidents | Incident | beacon-alert-mcp auto-tickets, simulated on-call |
| `SUP` | Support Escalations | Support | Simulated customer support |
| `SHOP` | ShopSphere Engineering | Bug, Task, Story | Simulated engineers |

**Components** are the canonical ShopSphere service names, for example `payments-service` and `orders-service` (see [ShopSphere §3](ShopSphere-Ecommerce-Technical-Documentation.md#3-services)).

**Priorities:** `Blocker`, `Critical`, `Major`, `Minor`, `Trivial`. These are the classic Jira names and match TriageIQ's severity mapping.

### 4.2 Custom fields

Custom fields use Jira-style IDs and are described by `GET /rest/api/2/field` and `jira_get_fields`. TriageIQ maps them through configuration, not hard-coded IDs.

| Field ID | Name | Type | Used for |
|---|---|---|---|
| `customfield_10101` | Root Cause Category | Select | Backtest labels and history matching |
| `customfield_10102` | Root Cause | Text | History matching, suggested actions |
| `customfield_10103` | Root Cause Service | Text (service name) | Backtest labels |
| `customfield_10104` | Linked Change ID | Text (`CHG-000123`) | Backtest labels, change evidence |
| `customfield_10105` | Source Alert ID | Text (`alt_…`) | Links auto-tickets to Beacon alerts |
| `customfield_10106` | Customer Impact | Select: `none`, `low`, `medium`, `high` | Ranking impact signal |
| `customfield_10107` | Affected Customers | Number | Ranking impact signal |

**Root Cause Category values** (shared with ShopSphere's ground truth):
`BAD_DEPLOY`, `CONFIG_CHANGE`, `FEATURE_FLAG`, `DB_MIGRATION`, `UPSTREAM_DEPENDENCY`, `THIRD_PARTY`, `CAPACITY`, `DATA_ISSUE`, `INFRA`, `UNKNOWN`.

### 4.3 Tables

| Table | Key columns |
|---|---|
| `projects` | `key`, `name`, `next_number` |
| `issues` | `id`, `key`, `project_key`, `issue_type`, `summary`, `description`, `priority`, `status`, `resolution`, `reporter`, `assignee`, `created`, `updated`, `resolution_date`, `custom_fields_json` |
| `issue_components` | `issue_id`, `component` |
| `issue_labels` | `issue_id`, `label` |
| `comments` | `id`, `issue_id`, `author`, `body`, `created`, `updated` |
| `issue_links` | `id`, `type` (`Relates`, `Duplicate`, `Causes`), `outward_issue_id`, `inward_issue_id` |
| `changelog` | `id`, `issue_id`, `author`, `created`, `items_json` |
| `users` | `name`, `display_name`, `active` (synthetic only) |
| `idempotency_keys` | `key`, `operation`, `result_ref`, `created` |
| `webhook_deliveries` | `id`, `event`, `target`, `status`, `attempts`, `last_error`, `next_attempt_at` |
| `audit_log` | `id`, `actor`, `operation`, `target`, `created` |

Every field change writes a `changelog` entry. TriageIQ needs the status history for flap detection and actionability.

### 4.4 Issue JSON shape

Responses follow the familiar Jira REST v2 shape. Text fields are plain text, not ADF. Timestamps use the Jira format `2026-12-01T07:42:11.000+0000` and are stored in UTC.

```json
{
  "id": "10423",
  "key": "INC-1423",
  "self": "http://127.0.0.1:8101/rest/api/2/issue/10423",
  "fields": {
    "project": { "key": "INC", "name": "Production Incidents" },
    "issuetype": { "name": "Incident" },
    "summary": "Checkout returns 500 for card payments",
    "description": "Multiple customers report failed card payments since ~07:40 UTC.",
    "priority": { "name": "Blocker" },
    "status": { "name": "Open", "statusCategory": { "key": "new" } },
    "resolution": null,
    "components": [{ "name": "payments-service" }],
    "labels": ["prod", "checkout"],
    "reporter": { "name": "support-bot", "displayName": "Support Bot" },
    "assignee": null,
    "created": "2026-12-01T07:42:11.000+0000",
    "updated": "2026-12-01T07:44:03.000+0000",
    "resolutiondate": null,
    "issuelinks": [
      { "type": { "name": "Relates" }, "outwardIssue": { "key": "INC-1390" } }
    ],
    "comment": {
      "total": 1,
      "comments": [
        {
          "id": "88201",
          "author": { "name": "oncall-payments-1", "displayName": "Payments On-call 1" },
          "body": "Seeing NullPointer-style errors in tokenizer logs.",
          "created": "2026-12-01T07:44:03.000+0000"
        }
      ]
    },
    "customfield_10101": null,
    "customfield_10102": null,
    "customfield_10103": null,
    "customfield_10104": null,
    "customfield_10105": null,
    "customfield_10106": { "value": "high" },
    "customfield_10107": 4
  },
  "changelog": {
    "histories": [
      {
        "id": "55011",
        "created": "2026-12-01T07:43:10.000+0000",
        "author": { "name": "oncall-payments-1" },
        "items": [{ "field": "assignee", "fromString": null, "toString": "oncall-payments-1" }]
      }
    ]
  }
}
```

---

## 5. Workflow and Status Model

```mermaid
stateDiagram-v2
  [*] --> Open
  Open --> InProgress: Start progress
  Open --> Resolved: Resolve
  InProgress --> Resolved: Resolve
  Resolved --> Closed: Close
  Resolved --> Reopened: Reopen
  Closed --> Reopened: Reopen
  Reopened --> InProgress: Start progress
  Reopened --> Resolved: Resolve
```

| Status | Status category |
|---|---|
| Open, Reopened | `new` |
| In Progress | `indeterminate` |
| Resolved, Closed | `done` |

- `Resolve` requires a resolution: `Fixed`, `Duplicate`, `Won't Fix`, `Cannot Reproduce`, or `Auto-Closed`.
- An invalid transition returns `INVALID_TRANSITION` with the allowed transitions.
- Rapid resolve and reopen cycles are allowed on purpose, so scenarios can produce flapping tickets.

---

## 6. MCP Interface

### 6.1 Conventions
- Tool names are prefixed with `jira_` to avoid collisions when several MCP servers are enabled in one client.
- Tools return **structured content** (Pydantic models) and a short text summary.
- `tools/list` returns tools in a **deterministic order**, as the 2026-07-28 specification recommends.
- Read tools have `readOnlyHint: true`. Write tools have accurate `destructiveHint` and `idempotentHint` annotations.
- Results are paginated. `max_results` is capped at 100.
- Errors are tool errors with a stable code prefix, for example `ISSUE_NOT_FOUND: INC-9999`.

### 6.2 Read tools

| Tool | Inputs | Output |
|---|---|---|
| `jira_search_issues` | `jql: str`, `start_at: int = 0`, `max_results: int = 50`, `fields: list[str] \| None`, `expand: list["changelog"] \| None` | `{ startAt, maxResults, total, issues[] }` |
| `jira_get_issue` | `key: str`, `expand: list["changelog", "comments", "links"] \| None` | Issue (§4.4) |
| `jira_get_comments` | `key: str`, `since: datetime \| None` | `{ total, comments[] }` |
| `jira_get_changelog` | `key: str`, `since: datetime \| None` | `{ histories[] }` |
| `jira_get_linked_issues` | `key: str`, `link_types: list[str] \| None` | `{ links[]: { type, direction, issue } }` |
| `jira_list_projects` | none | `{ projects[] }` |
| `jira_get_fields` | none | `{ fields[]: { id, name, type, allowed_values } }` |

There is **no similarity-search tool**. Real Jira does not provide one, so TriageIQ retrieves resolved incidents with JQL and ranks them itself. `text ~ "…"` keyword search is supported for exploration.

### 6.3 Write tools

Write tools are **disabled by default**. They are enabled only when `JIRA_MCP_ALLOW_WRITES=true`. When disabled, they return `WRITES_DISABLED`.

| Tool | Inputs | Notes |
|---|---|---|
| `jira_add_comment` | `key`, `body`, `idempotency_key` | Used by TriageIQ RCA write-back |
| `jira_add_labels` | `key`, `labels[]` | For example `triageiq-rca` |
| `jira_create_issue` | `project`, `issue_type`, `summary`, `description`, `priority`, `components[]`, `labels[]`, `custom_fields`, `idempotency_key` | For demos and Copilot experiments |
| `jira_transition_issue` | `key`, `to_status`, `resolution?`, `comment?` | Validated against §5 |
| `jira_link_issues` | `from_key`, `to_key`, `link_type` | `Relates`, `Duplicate`, `Causes` |

A repeated `idempotency_key` returns the original result without making a second change.

### 6.4 Resources

| URI | Content |
|---|---|
| `jira://projects` | Project list |
| `jira://fields` | Field metadata, including custom fields |
| `jira://issue/{key}` | Issue JSON with comments, links and changelog |

### 6.5 Prompts (optional, for Copilot users)

| Prompt | Purpose |
|---|---|
| `summarize_incident(key)` | Summarize an issue, its comments and linked issues |
| `find_related_incidents(key)` | Build a JQL query for resolved incidents on the same component |

### 6.6 Error codes

| Code | Meaning |
|---|---|
| `ISSUE_NOT_FOUND` | Unknown issue key |
| `PROJECT_NOT_FOUND` | Unknown project |
| `INVALID_JQL` | Parse error, with position and expected tokens |
| `UNSUPPORTED_JQL` | Valid JQL that the subset does not support |
| `INVALID_TRANSITION` | Transition not allowed, with allowed transitions |
| `INVALID_FIELD` | Unknown field or invalid value |
| `WRITES_DISABLED` | Write tool called while writes are disabled |
| `LIMIT_EXCEEDED` | Requested page size or query cost too large |

---

## 7. JQL Subset

The JQL parser produces an AST, which is compiled into **parameterized SQL**. User input is never concatenated into SQL.

### 7.1 Supported fields

`project`, `key`, `issuetype`, `status`, `statusCategory`, `priority`, `resolution`, `component`, `labels`, `reporter`, `assignee`, `created`, `updated`, `resolved`, `text`, and custom fields as `cf[10101]` or `"Root Cause Category"`.

### 7.2 Operators and syntax

| Feature | Examples |
|---|---|
| Comparison | `=`, `!=`, `>`, `>=`, `<`, `<=` |
| Sets | `IN (…)`, `NOT IN (…)` |
| Text | `text ~ "connection refused"`, `summary ~ "checkout"` |
| Empty checks | `IS EMPTY`, `IS NOT EMPTY` |
| Boolean | `AND`, `OR`, `NOT`, parentheses |
| Ordering | `ORDER BY updated DESC, key ASC` |
| Relative dates | `-15m`, `-2h`, `-7d`, `-4w` |
| Date functions | `now()`, `startOfDay()`, `startOfWeek()` |
| Absolute dates | `"2026-12-01 07:30"` (interpreted as UTC in this mock) |

### 7.3 Example queries used by TriageIQ

```text
# Ingestion polling fallback
project in (INC, SUP) AND updated >= -5m ORDER BY updated ASC

# Resolved incident history for matching and backtests
project = INC AND issuetype = Incident AND statusCategory = done
  AND "Root Cause Category" IS NOT EMPTY AND resolved >= -90d ORDER BY resolved DESC

# Related tickets for one service around an onset time
component = "payments-service" AND created >= "2026-12-01 06:40" AND created <= "2026-12-01 08:00"
```

---

## 8. REST API (Jira-like subset)

The REST API is for other demo apps and scripts. Paths are modeled on Jira REST v2, but exact Jira compatibility is not a goal.

| Method | Path | Description |
|---|---|---|
| `POST` | `/rest/api/2/issue` | Create an issue. Supports `Idempotency-Key` header |
| `GET` | `/rest/api/2/issue/{key}` | Get an issue. `expand=changelog` supported |
| `PUT` | `/rest/api/2/issue/{key}` | Update allowed fields |
| `POST` | `/rest/api/2/issue/{key}/comment` | Add a comment |
| `GET` | `/rest/api/2/issue/{key}/transitions` | List allowed transitions |
| `POST` | `/rest/api/2/issue/{key}/transitions` | Transition an issue |
| `POST` | `/rest/api/2/issueLink` | Link two issues |
| `GET` | `/rest/api/2/search?jql=…&startAt=…&maxResults=…` | Search |
| `GET` | `/rest/api/2/field` | Field metadata |
| `GET` | `/browse/{key}` | Read-only HTML view used by Slack and dashboard links |
| `POST` | `/admin/seed` | Load a seed bundle (admin only) |
| `POST` | `/admin/reset` | Reset the database (admin only) |
| `GET` | `/health` | Liveness, database status, webhook queue depth |

**Create example (used by beacon-alert-mcp):**

```http
POST /rest/api/2/issue
Authorization: Bearer <JIRA_LOCAL_API_TOKEN>
Idempotency-Key: beacon-alt_01JDX7Q9V3-firing
Content-Type: application/json

{
  "fields": {
    "project": { "key": "INC" },
    "issuetype": { "name": "Incident" },
    "summary": "[ALERT] PaymentsHigh5xxRatio on payments-service-2",
    "description": "5xx ratio 0.31 > 0.05 for 1m. Alert alt_01JDX7Q9V3.",
    "priority": { "name": "Critical" },
    "components": [{ "name": "payments-service" }],
    "labels": ["beacon", "auto"],
    "customfield_10105": "alt_01JDX7Q9V3"
  }
}
```

Errors use Jira's `{ "errorMessages": [...], "errors": { "field": "message" } }` shape.

---

## 9. Outbound Webhooks

| Event | Trigger |
|---|---|
| `jira:issue_created` | Issue created |
| `jira:issue_updated` | Any field, status or link change |
| `comment_created` | Comment added |

**Payload:**

```json
{
  "timestamp": 1764574931000,
  "webhookEvent": "jira:issue_updated",
  "issue": { "id": "10423", "key": "INC-1423", "fields": { "…": "…" } },
  "changelog": { "items": [{ "field": "status", "fromString": "Open", "toString": "In Progress" }] }
}
```

**Delivery:**
- Targets come from `JIRA_LOCAL_WEBHOOK_URLS`. The TriageIQ target is `http://127.0.0.1:8000/api/v1/ingest/jira/webhook`.
- Each request has `X-Webhook-Id` (unique delivery ID) and `X-Webhook-Signature: sha256=<hex>`, an HMAC-SHA256 of the raw body using `JIRA_WEBHOOK_SECRET`.
- Delivery uses an outbox table with retries and exponential backoff (5 attempts), then a dead-letter state visible in `/health`.
- Delivery is at-least-once, so TriageIQ deduplicates by `X-Webhook-Id` and by issue key plus `updated`.

---

## 10. Seed Data and History

History is generated by the ShopSphere simulator so that Jira, logs, alerts and changes describe the same events (see [ShopSphere §10](ShopSphere-Ecommerce-Technical-Documentation.md#10-history-and-seed-generator)). jira-local-mcp only loads the Jira part of the bundle.

| Data | Default volume (90 days) | Notes |
|---|---|---|
| Resolved incidents with root-cause fields | ~120 | Root cause category, service, linked change |
| Alert auto-tickets | ~600 | Many duplicate, flapping or auto-closed tickets |
| Support escalations | ~150 | Linked to incidents when relevant |
| Engineering bugs and tasks | ~80 | Background tickets |

- **Time anchoring:** bundle timestamps are relative. The loader shifts them so history ends just before "now".
- **Determinism:** the same `--seed` produces the same data.
- **No ground-truth leakage:** the bundle's `ground_truth.json` is never loaded into Jira. Only the root-cause fields a human would plausibly have recorded are stored, and some incidents deliberately have empty or `UNKNOWN` root causes.
- **Synthetic users only:** for example `oncall-payments-1` or `support-bot`. No real names or email addresses.

---

## 11. Configuration

| Variable | Default | Purpose |
|---|---|---|
| `JIRA_LOCAL_HOST` | `127.0.0.1` | Bind address |
| `JIRA_LOCAL_PORT` | `8101` | Port |
| `JIRA_LOCAL_DB` | `./var/jira-local.db` | SQLite path |
| `JIRA_LOCAL_BASE_URL` | `http://127.0.0.1:8101` | Used in `self` and browse links |
| `JIRA_LOCAL_API_TOKEN` | none (required for REST writes) | Bearer token for REST writes |
| `JIRA_MCP_TOKEN` | none | Optional bearer token for the local MCP endpoint |
| `JIRA_MCP_ALLOW_WRITES` | `false` | Enables MCP write tools |
| `JIRA_LOCAL_ADMIN_ENABLED` | `false` | Enables `/admin/*` |
| `JIRA_LOCAL_ADMIN_TOKEN` | none | Required for `/admin/*` |
| `JIRA_LOCAL_WEBHOOK_URLS` | empty | Comma-separated webhook targets |
| `JIRA_WEBHOOK_SECRET` | none | HMAC secret for webhook signatures |
| `JIRA_LOCAL_ALLOWED_ORIGINS` | `http://127.0.0.1,http://localhost` | Allowed `Origin` values for HTTP and MCP requests |

All tokens and secrets are environment variables. `.env` files are git-ignored. Never commit values.

---

## 12. Security

| Area | Control |
|---|---|
| Data | Synthetic data only. Do not import real Jira data unless it is sanitized and approved. |
| Network | Binds to `127.0.0.1` by default. In Docker Compose, ports are published to `127.0.0.1` only. |
| DNS rebinding | Validate the `Origin` header on Streamable HTTP, using the SDK's transport security options. |
| Authentication | Bearer tokens on REST writes and admin endpoints. The optional MCP bearer token is a local-demo simplification, not the MCP OAuth authorization flow. |
| Least privilege | MCP writes disabled by default. TriageIQ needs only `jira_add_comment` and `jira_add_labels`. |
| Injection | JQL is parsed and compiled to parameterized SQL. |
| Limits | Request body and comment size limits, page size cap of 100, query timeout. |
| Auditability | Every write is recorded in `audit_log` with actor and operation. |

---

## 13. Client Configuration

**TriageIQ** (Python SDK client):

```python
from mcp import Client

async with Client(settings.jira_mcp_url) as client:   # http://127.0.0.1:8101/mcp
    result = await client.call_tool(
        "jira_search_issues",
        {"jql": "project in (INC, SUP) AND updated >= -5m ORDER BY updated ASC", "max_results": 50},
    )
```

**VS Code, Copilot agent mode** (`.vscode/mcp.json`):

```json
{
  "servers": {
    "jira-local": { "type": "http", "url": "http://127.0.0.1:8101/mcp" }
  }
}
```

If `JIRA_MCP_TOKEN` is set, configure the header through an input variable instead of committing the token.

---

## 14. Testing

| Level | Coverage |
|---|---|
| Unit | JQL lexer and parser, SQL compilation, relative dates, transition rules, idempotency |
| Property-based | Random valid JQL never produces SQL errors. Invalid JQL always returns `INVALID_JQL` with a position. |
| MCP contract | Use an in-memory SDK client connected to the server object. Check tool names, deterministic order, input/output schemas and error codes. |
| REST contract | Create, get, comment, transition, search and field metadata responses |
| Webhooks | Signature correctness, retry and dead-letter behavior, at-least-once delivery |
| Seed | Same seed and anchor produce identical data. Root-cause fields never come from `ground_truth.json`. |
| Security | Writes rejected when disabled, admin endpoints rejected without a token, invalid `Origin` rejected |

---

## 15. Repository Structure

```
jira-local-mcp/
├── README.md
├── pyproject.toml
├── src/jira_local_mcp/
│   ├── app.py              # FastAPI app; mounts MCP at /mcp
│   ├── mcp_server.py       # MCPServer: tools, resources, prompts
│   ├── rest/               # Jira-like REST routes, admin routes
│   ├── jql/                # lexer.py, parser.py, compiler.py
│   ├── workflow.py         # statuses and transitions
│   ├── store/              # schema.sql, repository.py
│   ├── webhooks.py         # outbox, signing, retry
│   ├── seed.py             # bundle loader with time anchoring
│   └── web/                # /browse/{key} template
└── tests/
    ├── unit/
    ├── contract/
    └── security/
```

---

## 16. Acceptance Criteria

- [ ] `jira_search_issues` returns correct results for every query in §7.3.
- [ ] `jira_get_issue` returns comments, links and a complete changelog.
- [ ] Creating an issue through REST triggers a signed `jira:issue_created` webhook to TriageIQ.
- [ ] Write tools return `WRITES_DISABLED` by default and work when enabled.
- [ ] A seeded bundle produces the expected counts, and the same seed produces identical data.
- [ ] The server works from Copilot agent mode through `.vscode/mcp.json`.

---

## 17. Moving to Real Jira Later

TriageIQ depends on its `JiraClient` interface, not on this server. To use real Jira later:

1. Add a `JiraClient` implementation for the target Jira (Cloud or Data Center), or for an approved Jira MCP server.
2. Map priorities, statuses and custom field IDs in TriageIQ configuration.
3. Handle rich-text descriptions and comments if the target uses ADF.
4. Use read-only credentials first and keep write-back opt-in.
