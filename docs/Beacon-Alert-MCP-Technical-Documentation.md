# beacon-alert-mcp — Technical Documentation

> A local monitoring and alerting app for the ShopSphere demo. Beacon scrapes service metrics and health checks, evaluates alert rules, tracks the alert lifecycle, sends alert webhooks to TriageIQ, and can auto-create Jira incident tickets. It exposes alert history, statistics and metric queries through an MCP server.

| | |
|---|---|
| **Status** | Draft v0.1 (design) |
| **Used by** | TriageIQ (alert ingestion, flap and actionability history, velocity and dependency signals), ShopSphere scenario runner (simulated acknowledgements), Copilot agent mode |
| **Depends on** | ShopSphere `/metrics` and `/health/ready` endpoints, humio-log-mcp REST query API, jira-local-mcp REST API |
| **Proposed stack** | Python 3.11+, official MCP Python SDK v2 (`MCPServer`), FastAPI, SQLite, `prometheus_client` text parser, PyYAML, Pydantic |
| **Default address** | MCP `http://127.0.0.1:8103/mcp`, REST `http://127.0.0.1:8103/api/v1`, UI `http://127.0.0.1:8103/alerts` |
| **Related docs** | [TriageIQ](TriageIQ-Technical-Documentation.md), [jira-local-mcp](Jira-Local-MCP-Technical-Documentation.md), [humio-log-mcp](Humio-Log-MCP-Technical-Documentation.md), [ShopSphere](ShopSphere-Ecommerce-Technical-Documentation.md) |

---

## Table of Contents

1. [Purpose and Scope](#1-purpose-and-scope)
2. [Position in the Demo Ecosystem](#2-position-in-the-demo-ecosystem)
3. [Runtime and Technology](#3-runtime-and-technology)
4. [Metrics Collection](#4-metrics-collection)
5. [Alert Rules](#5-alert-rules)
6. [Alert Lifecycle](#6-alert-lifecycle)
7. [Notifications to TriageIQ](#7-notifications-to-triageiq)
8. [Jira Auto-Tickets](#8-jira-auto-tickets)
9. [Silences and Maintenance Windows](#9-silences-and-maintenance-windows)
10. [Data Model](#10-data-model)
11. [MCP Interface](#11-mcp-interface)
12. [REST API and UI](#12-rest-api-and-ui)
13. [How TriageIQ Uses It](#13-how-triageiq-uses-it)
14. [Seed Data](#14-seed-data)
15. [Configuration](#15-configuration)
16. [Security](#16-security)
17. [Testing](#17-testing)
18. [Repository Structure](#18-repository-structure)
19. [Acceptance Criteria](#19-acceptance-criteria)

---

## 1. Purpose and Scope

TriageIQ is meant to reduce alert fatigue, so the demo needs an alerting system that behaves like a real, imperfectly tuned one. Beacon produces the alert stream TriageIQ triages.

### Goals
- Scrape Prometheus-format metrics and run HTTP health checks against ShopSphere services.
- Evaluate threshold, ratio, health, log-count and absence rules.
- Track alerts through pending, firing, resolved, acknowledged and silenced states.
- Ship a **noisy legacy rule pack by default**: per-instance alerts, duplicate rules for one symptom, flapping health checks, low-value warnings and repeated notifications.
- Send signed alert webhooks to TriageIQ and auto-create Jira tickets for selected rules.
- Expose alerts, history, statistics, rules and metric series through MCP.

### Non-goals
- A full PromQL engine, Alertmanager compatibility or high-cardinality time-series storage.
- Direct paging or Slack notifications. TriageIQ is the component that notifies Slack.
- Production monitoring.

---

## 2. Position in the Demo Ecosystem

```mermaid
flowchart LR
  SS[ShopSphere services] -- scrape /metrics --> B[(beacon-alert-mcp)]
  B -- probe /health/ready --> SS
  B -- REST query: log_count rules --> H[humio-log-mcp]
  B -- REST: create, comment, resolve tickets --> J[jira-local-mcp]
  B -- signed webhook: alert events --> TIQ[TriageIQ]
  TIQ -- MCP: alerts, history, stats, metrics --> B
  OPS[ShopSphere scenario runner] -- REST: simulated acks --> B
  COP[Copilot agent mode] -- MCP read tools --> B
```

---

## 3. Runtime and Technology

| Item | Choice |
|---|---|
| Language | Python 3.11+ |
| MCP | Official MCP Python SDK v2 (`from mcp.server import MCPServer`), MCP specification revision 2026-07-28 |
| Transport | Streamable HTTP at `/mcp` |
| HTTP | FastAPI, with the MCP app mounted in the same ASGI app |
| Scheduler | One asyncio loop for scraping, health checks and rule evaluation |
| Storage | SQLite (WAL) |
| Rules | YAML files under `rules/`, validated with Pydantic, hot-reloadable |
| Port | `8103` |

---

## 4. Metrics Collection

### 4.1 Targets

Scrape targets come from the ShopSphere service catalog (`catalog/services.yaml`). Each instance is a target.

| Setting | Default |
|---|---|
| Scrape interval | 15 seconds |
| Scrape timeout | 5 seconds |
| Path | `/metrics` |
| Labels added by Beacon | `service`, `instance` |

A failed scrape records `up{service, instance} = 0`. Absence rules can alert on missing data.

### 4.2 Metrics used by rules

These metric names are defined by ShopSphere's shared observability library (see [ShopSphere §7.2](ShopSphere-Ecommerce-Technical-Documentation.md#72-metrics)).

| Metric | Type | Labels |
|---|---|---|
| `http_requests_total` | counter | `route`, `method`, `status_class` |
| `http_request_duration_seconds` | histogram | `route` |
| `dependency_requests_total` | counter | `dependency`, `outcome` |
| `dependency_request_duration_seconds` | histogram | `dependency` |
| `checkout_attempts_total` | counter | `outcome` |
| `payment_charges_total` | counter | `outcome` |
| `inventory_reservations_total` | counter | `outcome` |
| `db_pool_connections_in_use`, `db_pool_connections_max` | gauge | none |
| `notification_queue_depth` | gauge | none |
| `disk_usage_ratio` | gauge | `mount` |
| `process_resident_memory_bytes` | gauge | none |

### 4.3 Storage and retention

| Data | Resolution | Retention |
|---|---|---|
| Raw samples | 15 seconds | 6 hours |
| Rollups | 1 minute | 8 days |

- Counters are stored as raw values. Rates are computed at query time and handle counter resets.
- Rollups keep the last value for counters and histogram buckets, and min, max and average for gauges.
- Series cardinality is capped (default 5,000). New series beyond the cap are dropped and counted in `/health`.

---

## 5. Alert Rules

Rules use structured YAML instead of PromQL, so the evaluator stays small and testable.

### 5.1 Common fields

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | Stable rule ID |
| `name` | yes | Alert name shown to people, for example `PaymentsHigh5xxRatio` |
| `service` | yes | Owning service, or `*` for a rule applied to every catalog service |
| `severity` | yes | `critical`, `major`, `minor`, `warning`, `info` |
| `type` | yes | `threshold`, `ratio`, `health`, `log_count`, `absence` |
| `for` | no | How long the condition must hold before firing. Default `0s`. |
| `keep_firing_for` | no | Delay before resolving after the condition clears. Default `0s` (flappy). |
| `group_by` | no | Labels that define one alert. Default `[service, instance]` (one alert per instance). |
| `repeat_interval` | no | Re-send a firing notification after this interval. `0` disables. |
| `labels` | no | Extra labels, for example `team` |
| `annotations` | no | `summary`, `description`, `runbook_url`. Templates can use `{{ value }}`, `{{ threshold }}` and `{{ labels.instance }}`. |
| `create_jira` | no | Jira auto-ticket settings (§8) |
| `enabled` | no | Default `true` |

### 5.2 Rule types

| Type | Settings | Evaluates |
|---|---|---|
| `threshold` | `metric`, `match`, `function` (`rate`, `increase`, `avg`, `max`, `last`, `quantile`), `quantile?`, `window`, `op`, `threshold` | One metric aggregated over a window |
| `ratio` | `numerator {metric, match}`, `denominator {metric, match}`, `window`, `op`, `threshold`, `min_denominator` | Ratio of two rates. `min_denominator` avoids alerts on very low traffic. |
| `health` | `path`, `interval`, `timeout`, `failures_to_fire`, `successes_to_resolve` | Consecutive health-check results |
| `log_count` | `query` (CQL subset), `window`, `op`, `threshold` | Count from humio-log-mcp |
| `absence` | `metric`, `match` | No samples for the `for` duration |

`match` supports equality (`status_class: "5xx"`) and regex (`route: "=~/api/checkout.*"`).

### 5.3 Example: noisy legacy rules

```yaml
- id: payments-5xx-ratio
  name: PaymentsHigh5xxRatio
  service: payments-service
  severity: critical
  type: ratio
  numerator:   { metric: http_requests_total, match: { status_class: "5xx" } }
  denominator: { metric: http_requests_total }
  window: 1m
  op: ">"
  threshold: 0.05
  min_denominator: 0.2
  for: 30s
  group_by: [service, instance]           # one alert per instance
  repeat_interval: 10m
  annotations:
    summary: "5xx ratio {{ value }} > {{ threshold }} on {{ labels.instance }}"
  create_jira: { project: INC, mode: per_firing, auto_close: true }

- id: health-ready
  name: ServiceHealthCheckFailed
  service: "*"
  severity: major
  type: health
  path: /health/ready
  interval: 15s
  timeout: 2s
  failures_to_fire: 1                      # flaps on a single slow probe
  successes_to_resolve: 1

- id: shipping-disk-usage
  name: ShippingDiskUsageHigh
  service: shipping-service
  severity: warning
  type: threshold
  metric: disk_usage_ratio
  function: last
  window: 1m
  op: ">"
  threshold: 0.70                          # rarely actioned
  repeat_interval: 15m

- id: payments-error-logs
  name: PaymentsErrorLogsHigh
  service: payments-service
  severity: minor
  type: log_count
  query: "#service=payments-service level=ERROR"
  window: 5m
  op: ">"
  threshold: 20                            # duplicates the 5xx alert
```

### 5.4 Default legacy rule pack

| Rule | Severity | Noise it creates on purpose |
|---|---|---|
| `GatewayHigh5xxRatio` (per instance) | critical | Duplicate alerts per instance and for downstream failures |
| `PaymentsHigh5xxRatio` (per instance) | critical | Per-instance duplicates, one Jira ticket per firing |
| `OrdersCheckoutFailureRatio` | critical | Same symptom as payments and inventory failures |
| `PaymentsPSPTimeouts` | major | Overlaps with payments 5xx alerts |
| `InventoryLatencyP95High` | major | Overlaps with cart and orders dependency errors |
| `DbPoolSaturation` (per instance) | major | Overlaps with latency alerts |
| `ServiceHealthCheckFailed` (all services) | major | Flaps on single slow probes |
| `<Service>ErrorLogsHigh` (log_count) | minor | Duplicates metric-based alerts |
| `NotificationsQueueBacklog` | warning | Low threshold, frequent, usually harmless |
| `ShippingDiskUsageHigh` | warning | Repeats often and is almost never acknowledged |
| `ProcessMemoryHigh` | warning | Low-value warning |
| `MetricsAbsent` | major | Fires during restarts |

A `rules/tuned-example.yaml` pack can show what better rules look like, but it is disabled by default. The demo goal is to show TriageIQ reducing noise from the legacy pack, not to fix Beacon's rules first.

### 5.5 Evaluation

- Rules are evaluated every 15 seconds, or on each health probe for `health` rules.
- Each rule produces one value per `group_by` group.
- Rule files are hashed. The hash is stored as `rule_version` on every alert, so history can be traced to the rules that produced it.
- Evaluation is deterministic for a given set of samples, which keeps tests and backtests repeatable.

---

## 6. Alert Lifecycle

```mermaid
stateDiagram-v2
  [*] --> Inactive
  Inactive --> Pending: condition true
  Pending --> Inactive: condition false
  Pending --> Firing: condition true for "for"
  Firing --> Resolved: condition false for "keep_firing_for"
  Resolved --> Pending: condition true again
  Resolved --> [*]
```

| Concept | Behavior |
|---|---|
| Fingerprint | `sha256(rule_id + sorted group labels)`, shortened to 16 hex characters. Stable across firings. |
| Episode | Each Pending → Firing → Resolved cycle is one alert record with ID `alt_<ULID>`. |
| Acknowledgement | A flag on a firing alert with actor, time and note. It does not change the state. |
| Silenced | A flag set when an active silence matches. The alert is still evaluated and stored. |
| Occurrence count | Number of episodes for the fingerprint in the last 24 hours |
| Transitions | Every state change is stored for flap detection |

---

## 7. Notifications to TriageIQ

### 7.1 Events

| Event | When |
|---|---|
| `alert.firing` | Pending → Firing, and every `repeat_interval` while firing |
| `alert.resolved` | Firing → Resolved |
| `alert.acknowledged` | An alert is acknowledged |

Silenced alerts are not sent unless `BEACON_NOTIFY_SILENCED=true`. TriageIQ can still see them through MCP.

### 7.2 Payload

`POST http://127.0.0.1:8000/api/v1/ingest/events`

```json
{
  "version": "beacon.v1",
  "event": "alert.firing",
  "sent_at": "2026-12-01T07:41:30Z",
  "alert": {
    "id": "alt_01JDX7Q9V3",
    "fingerprint": "6c1f0a9e2b7d4f13",
    "rule_id": "payments-5xx-ratio",
    "rule_version": "9b2e41c0",
    "name": "PaymentsHigh5xxRatio",
    "status": "firing",
    "severity": "critical",
    "service": "payments-service",
    "labels": { "service": "payments-service", "instance": "payments-service-2", "team": "team-payments" },
    "annotations": { "summary": "5xx ratio 0.31 > 0.05 on payments-service-2" },
    "value": 0.31,
    "threshold": 0.05,
    "starts_at": "2026-12-01T07:41:00Z",
    "ends_at": null,
    "occurrence": 1,
    "acknowledged": false,
    "silenced": false,
    "jira_key": "INC-1424",
    "url": "http://127.0.0.1:8103/alerts/alt_01JDX7Q9V3"
  }
}
```

### 7.3 Delivery
- Headers: `X-Beacon-Delivery` (unique ID) and `X-Beacon-Signature: sha256=<hex>`, an HMAC-SHA256 of the raw body using `BEACON_WEBHOOK_SECRET`.
- At-least-once delivery through an outbox, with exponential backoff (5 attempts) and a dead-letter state shown in `/health`.
- TriageIQ deduplicates by `X-Beacon-Delivery` and by `alert.id` plus `event`.

### 7.4 Severity mapping for TriageIQ

| Beacon severity | TriageIQ declared severity |
|---|---|
| `critical` | Critical (0.85) |
| `major` | Major (0.60) |
| `minor` | Minor (0.30) |
| `warning` | Minor (0.30) |
| `info` | Trivial (0.10) |

Beacon never declares Blocker. TriageIQ reaches Blocker through Jira priority or its score.

---

## 8. Jira Auto-Tickets

Rules with `create_jira` create tickets in jira-local-mcp through its REST API.

| Setting | Values | Behavior |
|---|---|---|
| `project` | `INC` | Target project |
| `mode` | `per_firing` | A new ticket for every firing episode (noisy, default in the legacy pack) |
| | `reuse_recent` | Reopen the ticket for the same fingerprint if it was closed within `reopen_within` (creates flapping tickets) |
| `auto_close` | `true` \| `false` | On resolve, add a comment and transition to Resolved with resolution `Auto-Closed` |
| `priority` | optional | Overrides the default mapping: critical → Critical, major → Major, minor/warning → Minor, info → Trivial |

Every auto-ticket has component = service, labels `beacon` and `auto`, and `customfield_10105` (Source Alert ID). Requests use `Idempotency-Key: beacon-<alert_id>-<event>` so retries do not create duplicates.

---

## 9. Silences and Maintenance Windows

- A silence has label `matchers`, `starts_at`, `ends_at`, `comment` and `created_by`.
- Maintenance windows are created as silences by the ShopSphere scenario runner.
- Active silences are visible through MCP, so TriageIQ can record a `MAINTENANCE_WINDOW` decision.
- Inhibition rules (for example "suppress downstream alerts while the gateway is down") are supported in configuration but disabled in the legacy pack.

---

## 10. Data Model

| Table | Key columns |
|---|---|
| `rules` | `id`, `rule_version`, `definition_json`, `loaded_at` |
| `targets` | `service`, `instance`, `url`, `last_scrape_at`, `last_scrape_ok` |
| `series` | `id`, `metric`, `labels_json`, `labels_hash` |
| `samples_raw` | `series_id`, `ts_ms`, `value` |
| `samples_1m` | `series_id`, `minute_ms`, `last`, `min`, `max`, `avg` |
| `health_results` | `service`, `instance`, `ts_ms`, `ok`, `status_code`, `latency_ms`, `error` |
| `alerts` | `id`, `fingerprint`, `rule_id`, `rule_version`, `name`, `service`, `severity`, `status`, `labels_json`, `annotations_json`, `value`, `threshold`, `starts_at`, `ends_at`, `acknowledged_by`, `acknowledged_at`, `silenced`, `jira_key` |
| `alert_transitions` | `alert_id`, `fingerprint`, `from_state`, `to_state`, `ts_ms` |
| `silences` | `id`, `matchers_json`, `starts_at`, `ends_at`, `comment`, `created_by` |
| `deliveries` | `id`, `target`, `event`, `payload_json`, `status`, `attempts`, `next_attempt_at`, `last_error` |

---

## 11. MCP Interface

### 11.1 Conventions
- Tool names are prefixed with `beacon_`, listed in a deterministic order.
- Read tools have `readOnlyHint: true`. Results are structured and paginated with a `cursor`.
- Errors use stable codes: `ALERT_NOT_FOUND`, `RULE_NOT_FOUND`, `INVALID_TIME_RANGE`, `INVALID_MATCHER`, `LIMIT_EXCEEDED`, `WRITES_DISABLED`.

### 11.2 Read tools

| Tool | Inputs | Output |
|---|---|---|
| `beacon_list_alerts` | `status?`, `service?`, `severity?`, `rule_id?`, `since?`, `until?`, `include_silenced=true`, `limit=100`, `cursor?` | Alerts and `next_cursor` |
| `beacon_get_alert` | `alert_id` | Alert with transitions, notifications, Jira key and current value |
| `beacon_get_alert_history` | `fingerprint?` or `rule_id?`, `since`, `until` | Episodes and state transitions, used for flap detection |
| `beacon_get_alert_stats` | `since`, `until`, `group_by` (`fingerprint`, `rule_id`, `service`) | Per group: `fired`, `resolved`, `acknowledged`, `ack_ratio`, `median_duration_s`, `max_transitions_30m`, `jira_tickets` |
| `beacon_list_rules` | `service?` | Rules with `rule_version` |
| `beacon_get_rule` | `rule_id` | Rule definition |
| `beacon_query_metric` | `metric`, `match?`, `start`, `end`, `step="1m"`, `function="rate"`, `window="5m"`, `group_by?` | Time series |
| `beacon_get_health_status` | `service?` | Latest probe results per instance |
| `beacon_list_silences` | `active_only=true` | Silences |

### 11.3 Write tools

Disabled unless `BEACON_MCP_ALLOW_WRITES=true`. TriageIQ does not need them.

| Tool | Inputs |
|---|---|
| `beacon_ack_alert` | `alert_id`, `actor`, `note?` |
| `beacon_create_silence` | `matchers`, `starts_at`, `ends_at`, `comment`, `created_by` |
| `beacon_expire_silence` | `silence_id` |

### 11.4 Resources

| URI | Content |
|---|---|
| `beacon://rules` | All loaded rules |
| `beacon://rule/{id}` | One rule |
| `beacon://alert/{id}` | One alert with history |

---

## 12. REST API and UI

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/alerts` | List alerts (same filters as MCP) |
| `GET` | `/api/v1/alerts/{id}` | Alert details |
| `POST` | `/api/v1/alerts/{id}/ack` | Acknowledge (used by simulated responders) |
| `GET` / `POST` | `/api/v1/silences` | List or create silences |
| `DELETE` | `/api/v1/silences/{id}` | Expire a silence |
| `GET` | `/api/v1/rules` | List rules |
| `POST` | `/api/v1/rules/reload` | Reload rule files |
| `GET` | `/api/v1/metrics/query` | Metric series |
| `GET` | `/alerts`, `/alerts/{id}` | Simple read-only HTML views |
| `GET` | `/health` | Scrape status, evaluation lag, delivery backlog, dropped series |
| `GET` | `/metrics` | Beacon's own metrics |
| `POST` | `/admin/seed`, `/admin/reset` | Seed or reset (admin only) |

Write endpoints require `Authorization: Bearer <BEACON_API_TOKEN>`.

---

## 13. How TriageIQ Uses It

| TriageIQ need | Beacon source |
|---|---|
| Live alert events | Signed webhooks (§7), with `beacon_list_alerts(since=…)` polling to reconcile missed deliveries |
| Flap detection | `beacon_get_alert_history` transitions |
| Historical actionability | `beacon_get_alert_stats(group_by="fingerprint")` `ack_ratio`, combined with Jira activity |
| Velocity signal | `beacon_query_metric` for error rates against a baseline |
| Dependency ordering in RCA | `beacon_query_metric` for `dependency_requests_total{outcome!="success"}` per service, to find which service degraded first |
| Maintenance windows | `beacon_list_silences` |
| Evidence links | Alert `url` and Jira key |

---

## 14. Seed Data

The ShopSphere history generator writes `beacon/` files in the seed bundle (see [ShopSphere §10](ShopSphere-Ecommerce-Technical-Documentation.md#10-history-and-seed-generator)).

| Data | Default |
|---|---|
| Alert episodes and transitions | 30 days, consistent with Jira incidents and auto-tickets |
| Acknowledgements | Realistic ratios: high for real incidents, near zero for low-value warnings |
| Metric rollups | 8 days at 1-minute resolution for rule-relevant series |
| Silences | A few past maintenance windows |

Seed alerts carry the `rule_version` of the legacy pack, so TriageIQ replay results are reproducible.

---

## 15. Configuration

| Variable | Default | Purpose |
|---|---|---|
| `BEACON_HOST` | `127.0.0.1` | Bind address |
| `BEACON_PORT` | `8103` | Port |
| `BEACON_DB` | `./var/beacon.db` | SQLite path |
| `BEACON_CATALOG_PATH` | `../shopsphere/catalog/services.yaml` | Scrape targets and service metadata |
| `BEACON_RULES_DIR` | `./rules` | Rule files |
| `BEACON_RULE_PACK` | `legacy-noisy` | Active rule pack |
| `BEACON_SCRAPE_INTERVAL` | `15s` | Scrape interval |
| `BEACON_WEBHOOK_URLS` | `http://127.0.0.1:8000/api/v1/ingest/events` | Notification targets |
| `BEACON_WEBHOOK_SECRET` | none | HMAC secret |
| `BEACON_NOTIFY_SILENCED` | `false` | Send silenced alerts |
| `BEACON_JIRA_URL` | `http://127.0.0.1:8101` | jira-local-mcp REST base URL |
| `BEACON_JIRA_TOKEN` | none | jira-local-mcp REST token |
| `BEACON_HUMIO_URL` | `http://127.0.0.1:8102` | humio-log-mcp base URL |
| `BEACON_HUMIO_TOKEN` | none | humio-log-mcp query token |
| `BEACON_API_TOKEN` | none (required for REST writes) | REST write token |
| `BEACON_MCP_TOKEN` | none | Optional local MCP bearer token |
| `BEACON_MCP_ALLOW_WRITES` | `false` | Enables MCP write tools |
| `BEACON_ADMIN_ENABLED` / `BEACON_ADMIN_TOKEN` | `false` / none | Admin endpoints |
| `BEACON_ALLOWED_ORIGINS` | `http://127.0.0.1,http://localhost` | Allowed `Origin` values |

---

## 16. Security

| Area | Control |
|---|---|
| Network | Bind to `127.0.0.1`. Scrape only targets from the catalog file. |
| SSRF | Rules cannot define arbitrary URLs. Health checks use catalog targets and a fixed path allow-list. |
| DNS rebinding | Validate `Origin` on Streamable HTTP with the SDK's transport security options. |
| Authentication | Bearer tokens for REST writes, admin and outgoing calls. The optional MCP bearer token is a local-demo simplification. |
| Webhooks | HMAC-signed bodies. Secrets only in environment variables. |
| Least privilege | MCP writes disabled by default. |
| Limits | Rule count, series cardinality, query range and request size limits |

---

## 17. Testing

| Level | Coverage |
|---|---|
| Unit | Prometheus text parsing, rate with counter resets, histogram quantiles, each rule type, templating |
| Lifecycle | Pending, firing, resolved and flapping sequences from scripted samples, with exact transition times |
| Golden | Scripted ShopSphere metric streams produce the expected alerts for each scenario |
| Integration | Webhook signing and retries, Jira auto-ticket modes, humio `log_count` queries |
| MCP contract | In-memory SDK client: tool list and order, schemas, pagination, error codes, writes disabled |
| Security | Invalid tokens and `Origin` rejected, rules cannot reach non-catalog URLs |

---

## 18. Repository Structure

```
beacon-alert-mcp/
├── README.md
├── pyproject.toml
├── rules/
│   ├── legacy-noisy.yaml
│   └── tuned-example.yaml
├── src/beacon_alert_mcp/
│   ├── app.py              # FastAPI app; mounts MCP at /mcp
│   ├── mcp_server.py       # MCPServer tools and resources
│   ├── scrape/             # targets.py, scraper.py, parser.py
│   ├── tsdb/               # store.py, rollup.py, query.py
│   ├── rules/              # models.py, loader.py, evaluator.py, types/
│   ├── lifecycle.py        # state machine, fingerprints, transitions
│   ├── notify/             # webhook.py, outbox.py
│   ├── integrations/       # jira.py, humio.py
│   ├── silences.py
│   ├── rest.py
│   ├── web/                # /alerts views
│   └── seed.py
└── tests/
    ├── unit/
    ├── lifecycle/
    ├── golden/
    ├── integration/
    ├── contract/
    └── security/
```

---

## 19. Acceptance Criteria

- [ ] Beacon scrapes all ShopSphere instances and shows healthy targets in `/health`.
- [ ] Each ShopSphere scenario produces its expected alerts, including duplicates and flapping where designed.
- [ ] TriageIQ receives signed webhooks for firing, resolved and acknowledged events.
- [ ] Jira auto-tickets follow the configured mode and include the source alert ID.
- [ ] `beacon_get_alert_stats` reports acknowledgement ratios and flap counts that match seeded history.
- [ ] The server works from Copilot agent mode through `.vscode/mcp.json`.
