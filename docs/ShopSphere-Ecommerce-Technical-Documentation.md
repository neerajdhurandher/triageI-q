# ShopSphere — E-commerce Demo Platform Technical Documentation

> ShopSphere is a small multi-service e-commerce application built to be monitored by TriageIQ. It emits realistic logs, metrics, health checks, deploys and config changes, and it has controlled fault injection and repeatable incident scenarios. Together with jira-local-mcp, humio-log-mcp and beacon-alert-mcp, it forms the demo environment for TriageIQ.

| | |
|---|---|
| **Status** | Draft v0.1 (design) |
| **Purpose** | Realistic system under observation for TriageIQ demos, tests and backtests |
| **Proposed stack** | Python 3.11+, FastAPI, httpx, SQLite per service, `prometheus_client`, Docker Compose |
| **Entry point** | Storefront and API through `api-gateway` at `http://127.0.0.1:8080` |
| **Ops control plane** | `shopsphere-ops` at `http://127.0.0.1:8090` |
| **Related docs** | [TriageIQ](TriageIQ-Technical-Documentation.md), [jira-local-mcp](Jira-Local-MCP-Technical-Documentation.md), [humio-log-mcp](Humio-Log-MCP-Technical-Documentation.md), [beacon-alert-mcp](Beacon-Alert-MCP-Technical-Documentation.md) |

---

## Table of Contents

1. [Purpose and Scope](#1-purpose-and-scope)
2. [Architecture Overview](#2-architecture-overview)
3. [Services](#3-services)
4. [APIs](#4-apis)
5. [Checkout Flow and Failure Handling](#5-checkout-flow-and-failure-handling)
6. [Data](#6-data)
7. [Observability Contract](#7-observability-contract)
8. [Ops Control Plane (shopsphere-ops)](#8-ops-control-plane-shopsphere-ops)
9. [Incident Scenarios](#9-incident-scenarios)
10. [History and Seed Generator](#10-history-and-seed-generator)
11. [Traffic Generator](#11-traffic-generator)
12. [Running Locally](#12-running-locally)
13. [Configuration](#13-configuration)
14. [Security](#14-security)
15. [Testing](#15-testing)
16. [Workspace Structure](#16-workspace-structure)
17. [Acceptance Criteria](#17-acceptance-criteria)

---

## 1. Purpose and Scope

TriageIQ needs a believable production-like system to watch. ShopSphere provides:

- A working shop: browse products, manage a cart, check out, pay and ship.
- Several services with real dependencies, so failures spread and create duplicate symptoms.
- Consistent logs, metrics and health checks that feed humio-log-mcp and beacon-alert-mcp.
- Deploys, config changes, feature flags and migrations recorded in a change feed.
- Repeatable scenarios with known causes, so TriageIQ's output can be checked.
- Generated history that is consistent across Jira, logs, alerts and changes.

### Non-goals
- Real payments, shipping, email or customer data.
- Production-grade scalability, security hardening or UI design.

---

## 2. Architecture Overview

```mermaid
flowchart LR
  TG[traffic-gen] --> GW[api-gateway]
  GW --> US[users-service]
  GW --> CAT[catalog-service]
  GW --> CART[cart-service]
  GW --> ORD[orders-service]
  CAT -. soft .-> INV[inventory-service]
  CART --> CAT
  CART --> INV
  ORD --> CART
  ORD --> INV
  ORD --> PAY[payments-service]
  ORD --> SHIP[shipping-service]
  ORD -. async .-> NOTIF[notifications-service]
  PAY --> PSP[external-psp]
  SHIP --> CARRIER[external-carrier]

  subgraph EXT[external-sim]
    PSP
    CARRIER
  end

  OPS[shopsphere-ops] -. deploy, config, flags, faults .-> GW & PAY & INV & ORD

  subgraph OBS[Observability and ticketing]
    H[humio-log-mcp]
    B[beacon-alert-mcp]
    J[jira-local-mcp]
  end

  GW & US & CAT & CART & INV & ORD & PAY & SHIP & NOTIF -- logs --> H
  B -- scrape metrics and health --> GW & US & CAT & CART & INV & ORD & PAY & SHIP & NOTIF
  B --> J
  OPS -- change feed --> TIQ[TriageIQ]
  B -- alert webhooks --> TIQ
  J -- issue webhooks --> TIQ
  TIQ -- MCP --> H & B & J
  TIQ --> SLACK[Slack incoming webhook]
```

---

## 3. Services

These names are canonical. They are used as Jira components, log `#service` tags, Beacon `service` labels and TriageIQ service names.

| Service | Port | Instances | Responsibility | Depends on | Tier | Owner team |
|---|---|---|---|---|---|---|
| `api-gateway` | 8080 | 2 | Routing, JWT validation, rate limiting, simple storefront UI | users, catalog, cart, orders | 0 | `team-platform` |
| `users-service` | 8081 | 1 | Fake sign-in, JWT issuing, profiles | none | 1 | `team-identity` |
| `catalog-service` | 8082 | 1 | Products, search, prices, search cache | inventory (soft, stock badge) | 1 | `team-catalog` |
| `cart-service` | 8083 | 1 | Cart operations, price snapshot | catalog, inventory | 1 | `team-checkout` |
| `inventory-service` | 8084 | 1 | Stock levels and reservations | own database | 1 | `team-fulfilment` |
| `orders-service` | 8085 | 2 | Checkout orchestration and order history | cart, inventory, payments, shipping, notifications (async) | 0 | `team-checkout` |
| `payments-service` | 8086 | 2 | Card and wallet payments, card tokenization, refunds | external-psp | 0 | `team-payments` |
| `shipping-service` | 8087 | 1 | Quotes and shipments | external-carrier | 2 | `team-fulfilment` |
| `notifications-service` | 8088 | 1 | Order emails and SMS written to a fake outbox | none | 3 | `team-engagement` |
| `external-sim` | 8089 | 1 | Simulated payment provider (`external-psp`) and carrier (`external-carrier`) | none | external | `vendor` |
| `shopsphere-ops` | 8090 | 1 | Deploys, config, flags, migrations, faults, change feed, scenarios | all services | n/a | `team-sre` |
| `traffic-gen` | none | 1 | Synthetic shoppers | api-gateway | n/a | `team-sre` |

Services with two instances let Beacon produce per-instance duplicate alerts, which is part of the noise TriageIQ must handle.

### 3.1 Service catalog

`shopsphere/catalog/services.yaml` is the single source of service metadata. Beacon uses it for scrape targets. TriageIQ uses it for tiers, owners, dependencies and Slack routing.

```yaml
services:
  - name: payments-service
    tier: 0
    owner_team: team-payments
    slack_route: payments          # optional key mapped to a webhook in TriageIQ config
    jira_component: payments-service
    slo: { availability: 0.999, latency_p95_ms: 800 }
    depends_on:
      - { service: external-psp, kind: sync }
    instances:
      - { id: payments-service-1, url: "http://payments-service-1:8086" }
      - { id: payments-service-2, url: "http://payments-service-2:8086" }

  - name: external-psp
    tier: external
    owner_team: vendor
    depends_on: []
    instances:
      - { id: external-sim-1, url: "http://external-sim:8089", path_prefix: /psp }
```

There are two catalog files with the same content and different URLs:
- `services.yaml` for Docker Compose network addresses.
- `services.local.yaml` for running services directly on the host (see §12.3).

---

## 4. APIs

### 4.1 Customer API (through `api-gateway`)

| Method | Path | Service |
|---|---|---|
| `POST` | `/api/auth/login` | users |
| `GET` | `/api/me` | users |
| `GET` | `/api/products?q=&category=&page=` | catalog |
| `GET` | `/api/products/{id}` | catalog |
| `GET` | `/api/cart` | cart |
| `POST` | `/api/cart/items` | cart |
| `DELETE` | `/api/cart/items/{item_id}` | cart |
| `POST` | `/api/checkout` | orders. Requires `Idempotency-Key`. |
| `GET` | `/api/orders` and `/api/orders/{id}` | orders |
| `GET` | `/` | Simple storefront page |

### 4.2 Internal APIs

| Service | Endpoints |
|---|---|
| inventory | `POST /internal/reservations`, `POST /internal/reservations/{id}/commit`, `POST /internal/reservations/{id}/release`, `GET /internal/stock/{product_id}` |
| payments | `POST /internal/charges` (idempotent), `POST /internal/refunds` |
| shipping | `POST /internal/quotes`, `POST /internal/shipments` |
| notifications | `POST /internal/notifications` (accepted with HTTP 202 and queued) |
| external-sim | `POST /psp/charges`, `POST /psp/refunds`, `POST /carrier/shipments` |

### 4.3 Standard endpoints on every service

| Path | Purpose |
|---|---|
| `/health/live` | Process is running |
| `/health/ready` | Ready to serve: database and required dependencies reachable |
| `/metrics` | Prometheus text format |
| `/version` | `service`, `version`, `git_sha` (synthetic), `config_hash`, `deployed_at` |
| `/admin/*` | Version, config, flag and fault control. Only `shopsphere-ops` may call it, with the admin token. |

---

## 5. Checkout Flow and Failure Handling

```mermaid
sequenceDiagram
  participant C as Shopper
  participant GW as api-gateway
  participant O as orders-service
  participant CT as cart-service
  participant I as inventory-service
  participant P as payments-service
  participant PSP as external-psp
  participant S as shipping-service
  participant N as notifications-service

  C->>GW: POST /api/checkout (Idempotency-Key)
  GW->>O: forward with traceparent
  O->>CT: get cart
  O->>I: reserve stock
  O->>P: charge (idempotency key)
  P->>P: tokenize card
  P->>PSP: charge
  PSP-->>P: approved
  P-->>O: charge id
  O->>O: create order (CONFIRMED)
  O->>I: commit reservation
  O->>S: create shipment
  O-)N: send confirmation (async)
  O-->>GW: 201 order
  GW-->>C: order confirmed
```

| Failure | Handling |
|---|---|
| Stock unavailable | Order not created. `checkout_attempts_total{outcome="stock_unavailable"}`. HTTP 409. |
| Payment declined | Release reservation. `outcome="payment_declined"`. HTTP 402. |
| Payment error or timeout | Release reservation. `outcome="payment_error"`. HTTP 502 or 504. |
| Order write fails after charge | Refund the charge and release the reservation (compensation) |
| Shipping fails | Order stays confirmed with status `FULFILMENT_PENDING`. A background retry runs. |
| Notification fails | Retried in the background. Never fails checkout. |

| Call | Timeout | Retries |
|---|---|---|
| orders → inventory | 1 s | 2 (idempotent) |
| orders → payments | 3 s | 1, with the same idempotency key |
| payments → external-psp | 2.5 s | 0. Circuit breaker opens at 50% failures over 30 s. |
| orders → shipping | 2 s | Background retry |
| cart → catalog / inventory | 800 ms | 1 |

Timeouts, retries and breaker settings are config keys, so config-change scenarios have real effects.

---

## 6. Data

| Service | Store | Main tables |
|---|---|---|
| users | SQLite | `users`, `sessions` |
| catalog | SQLite + in-memory search cache | `products`, `categories`, `prices` |
| cart | SQLite | `carts`, `cart_items` |
| inventory | SQLite with a configurable connection pool | `stock`, `reservations` |
| orders | SQLite | `orders`, `order_items`, `idempotency_keys`, `outbox` |
| payments | SQLite | `charges`, `refunds`, `idempotency_keys` |
| shipping | SQLite | `shipments` |
| notifications | SQLite | `outbox` |

**Synthetic data rules:**
- About 200 generated products and 500 generated users. Names are invented, not real people.
- No real email addresses or phone numbers. Use the reserved `example.invalid` domain if an address-like value is needed.
- Payments use fake tokens such as `tok_test_…`. Card numbers are never generated, stored or logged.
- Logs store `user_ref`, a hash of the synthetic user ID.

---

## 7. Observability Contract

All services use the shared library `shopsphere_common`, so every service emits the same fields and metric names. A contract test checks this for each service.

### 7.1 Logs

- Structured JSON, using the schema in [humio-log-mcp §4](Humio-Log-MCP-Technical-Documentation.md#4-log-event-schema).
- Shipped in batches (every second or 500 events) to `POST /api/v1/ingest/humio-structured`.
- If humio-log-mcp is unavailable, events go to a local JSON Lines spool and are replayed later.
- One `request` log per inbound request, one `dependency` log per outbound call, and `app` logs for business events and errors.
- Errors always include `error.type`, `error.message` and a stable `error.location`.
- `shopsphere-ops` logs `deploy` and `config` events with the matching `change.id`.

### 7.2 Metrics

| Metric | Type | Labels |
|---|---|---|
| `http_requests_total` | counter | `route`, `method`, `status_class` |
| `http_request_duration_seconds` | histogram | `route` |
| `dependency_requests_total` | counter | `dependency`, `outcome` (`success`, `error`, `timeout`, `circuit_open`) |
| `dependency_request_duration_seconds` | histogram | `dependency` |
| `checkout_attempts_total` (orders) | counter | `outcome` (`success`, `stock_unavailable`, `payment_declined`, `payment_error`, `error`) |
| `payment_charges_total` (payments) | counter | `outcome`, `method` |
| `inventory_reservations_total` (inventory) | counter | `outcome` |
| `db_pool_connections_in_use`, `db_pool_connections_max` | gauge | none |
| `notification_queue_depth` (notifications) | gauge | none |
| `disk_usage_ratio` | gauge | `mount` (simulated) |
| `process_resident_memory_bytes` | gauge | none |
| `service_info` | gauge, value 1 | `version`, `config_hash` |

Beacon adds the `service` and `instance` labels when it scrapes. Route labels use templates such as `/api/orders/{id}` to keep cardinality low.

### 7.3 Tracing

- W3C `traceparent` is accepted or created at the gateway and passed on every internal call.
- `trace_id` and `span_id` are written to every log line.
- Full OpenTelemetry export is optional and out of scope for the MVP. `humio_get_trace` rebuilds a request path from logs.

### 7.4 Health and version
- `/health/ready` fails when the database or a required dependency is unavailable.
- `/version` and `service_info` let TriageIQ and Beacon see the running version and config.

---

## 8. Ops Control Plane (shopsphere-ops)

`shopsphere-ops` simulates the deployment and configuration tooling of a real organization. It also runs scenarios.

### 8.1 Deploys and rollbacks

`POST /api/deploys`

```json
{ "service": "payments-service", "version": "2.14.0", "author": "ci-bot", "notes": "Tokenizer refactor" }
```

- Calls each instance's `/admin/version` in a rolling order, about 20 seconds apart.
- A version can be linked to a **fault profile** in `fault_profiles/` (for example `2.14.0 → tokenizer_null_bug`). The link is private to ShopSphere.
- Records a `deploy` change and logs a `deploy` event.
- `POST /api/rollbacks` with `{ "service", "to_version" }` restores a previous version and records a `rollback` change.

### 8.2 Config changes, feature flags and migrations

| Endpoint | Example | Real effect |
|---|---|---|
| `POST /api/config-changes` | `inventory-service: db_pool_size 20 → 2` | Pool limit applied immediately |
| `POST /api/flags` | `catalog.search_cache = false` | Search bypasses the cache |
| `POST /api/migrations` | `orders-service: add_index_orders_created_at` | Holds the orders database lock for the configured duration |

Each action records a change (`config`, `feature_flag` or `migration`) and logs an event.

### 8.3 Change feed

`GET /api/changes?since=&until=&service=&kind=&limit=`

```json
{
  "changes": [
    {
      "id": "CHG-000123",
      "service": "payments-service",
      "kind": "deploy",
      "summary": "Deploy payments-service 2.13.4 -> 2.14.0",
      "version_from": "2.13.4",
      "version_to": "2.14.0",
      "author": "ci-bot",
      "started_at": "2026-12-01T07:35:40Z",
      "occurred_at": "2026-12-01T07:36:02Z",
      "status": "completed",
      "ref_url": "http://127.0.0.1:8090/changes/CHG-000123"
    }
  ],
  "next_cursor": null
}
```

- `kind` is one of `deploy`, `rollback`, `config`, `feature_flag`, `migration`.
- `occurred_at` is when the change finished rolling out.
- An optional signed push to TriageIQ `POST /api/v1/ingest/events` uses `version: "shopsphere-ops.v1"`, event `change.completed`, `X-ShopSphere-Delivery` and `X-ShopSphere-Signature: sha256=<hex>` (HMAC-SHA256 with `SHOPSPHERE_WEBHOOK_SECRET`).

### 8.4 No ground-truth leakage

Scenarios would be meaningless if TriageIQ could read the answer. These rules keep them honest:

| Data | Visible to TriageIQ? |
|---|---|
| Deploys, rollbacks, config changes, flags, migrations | Yes. Real organizations record these. |
| Fault profiles and fault injections | **No.** Not logged to humio-log-mcp, not in the change feed, not in Jira. |
| Scenario `expect` blocks and `ground_truth.json` | **No.** Used only by test harnesses. |
| External provider degradation | Only through symptoms: timeouts, errors and latency |

Fault actions are recorded only in `shopsphere-ops`'s private audit log.

### 8.5 Fault injection

Faults run inside `shopsphere_common` and are enabled only when `SHOPSPHERE_CHAOS_ENABLED=true`.

| Fault type | Effect |
|---|---|
| `latency` | Adds delay to an inbound route or a dependency call, with a probability |
| `error` | Returns a status code on a route, with a probability |
| `exception` | Raises a chosen exception at a named code point, for example `payments.tokenize_card` |
| `dependency_timeout` | Makes calls to a dependency time out |
| `db_lock` | Holds a database lock, causing waits and timeouts |
| `resource_pressure` | Raises simulated memory or disk gauges |
| `health_flap` | Makes `/health/ready` slow or failing intermittently |

`POST /api/faults` takes `{ service, type, params, duration }`. `DELETE /api/faults/{id}` removes a fault. All faults expire automatically.

---

## 9. Incident Scenarios

### 9.1 Scenario catalog

| Scenario | Hidden cause | Symptoms | Expected TriageIQ outcome |
|---|---|---|---|
| `bad-deploy-payments` | Deploy `payments-service` 2.14.0 with a card tokenizer bug (`TypeError` at `payments/tokenizer.py:tokenize_card`) affecting about 40% of card payments | Per-instance payments 5xx alerts, gateway 5xx, checkout failure ratio, error-log alerts, 2–4 auto INC tickets, 3 SUP tickets | One **Blocker** cluster. Top hypothesis: `CHANGE`, the payments deploy. Matches a past tokenizer incident. Suggests rollback. |
| `psp-degradation` | `external-psp` latency of 4 s and 60% timeouts. Red herring: an unrelated `catalog-service` deploy 25 minutes earlier. | PSP timeouts, circuit-open logs, payments 5xx, checkout failures | **Critical or Blocker**. Top hypothesis: `UPSTREAM_DEPENDENCY` on `external-psp`. The catalog deploy ranks lower. |
| `inventory-pool-config` | Config change `inventory-service` `db_pool_size` 20 → 2 | Inventory p95 latency, pool saturation, cart and orders timeouts, gateway 5xx | **Critical**. Top hypothesis: `CHANGE` (config). Inventory degraded before its callers. |
| `catalog-cache-recurrence` | Feature flag `catalog.search_cache` turned off. History has two similar past incidents fixed by turning the cache back on. | Search latency alerts, Critical SUP tickets about slow search | **Critical**. Top hypothesis: `CHANGE` (feature flag), supported by a `RECURRING` match and the past fix |
| `noise-storm` | No real incident. Health flapping on `notifications-service`, disk warnings on `shipping-service`, queue backlog and memory warnings. | Many alerts and auto-tickets | **No Critical Slack alerts**. Noise ledger shows `FLAPPING`, `LOW_ACTIONABILITY` and `DEDUPED`. Items appear in the digest. |
| `hidden-critical-in-noise` | `noise-storm`, then 6 minutes later an `orders-service` migration holds the database lock | Noise plus checkout timeouts and failures | Critical Slack alert despite the noise. Top hypothesis: `CHANGE` (migration). **Missed criticals = 0.** |
| `low-impact-notifications-outage` | `notifications-service` stops | Health and queue alerts. Checkout still succeeds. | **High or Normal**. No page. Visible on the board. |

### 9.2 Scenario file format

```yaml
name: bad-deploy-payments
description: Card tokenizer regression shipped in payments-service 2.14.0
duration: 12m
steps:
  - at: 0m
    action: deploy
    service: payments-service
    version: "2.14.0"
    author: ci-bot
  - at: 3m
    action: jira.create
    template: support/card-payment-failed
    count: 3
    spread: 4m
  - at: 7m
    action: beacon.ack
    match: { rule_id: payments-5xx-ratio }
    actor: oncall-payments-1
  - at: 10m
    action: pause            # presenter rolls back from the ops UI
expect:                      # test harness only, never visible to TriageIQ
  root_cause: { category: BAD_DEPLOY, service: payments-service, change: "@steps[0]" }
  triageiq:
    min_class: Blocker
    top_hypothesis: { type: CHANGE, service: payments-service }
    max_slack_messages_before_rca: 1
```

| Action | Purpose |
|---|---|
| `deploy`, `rollback`, `config`, `flag`, `migration` | Recorded changes |
| `fault.add`, `fault.remove` | Hidden faults |
| `jira.create`, `jira.comment`, `jira.transition` | Simulated support and on-call activity |
| `beacon.ack`, `beacon.silence` | Simulated responders and maintenance windows |
| `traffic.set` | Change load, for example a sale spike |
| `wait`, `pause` | Timing and presenter control |

API: `GET /api/scenarios`, `POST /api/scenarios/{name}/run`, `GET /api/scenario-runs/{id}`, `POST /api/scenario-runs/{id}/stop`. CLI: `shopsphere-sim run bad-deploy-payments`.

### 9.3 Suggested demo run

1. Load history: `make seed`.
2. Start traffic and the `noise-storm` scenario. Beacon and Jira fill with noise, and TriageIQ sends no Critical Slack alert.
3. Run `hidden-critical-in-noise`. Slack receives one Critical alert. The RCA ranks the migration first.
4. Run `bad-deploy-payments`. Slack receives a Blocker alert, then the RCA summary. Roll back from the ops UI.
5. Alerts resolve, and TriageIQ posts the resolution.
6. Show the TriageIQ impact panel: pages avoided, noise reduction and backtest accuracy.

---

## 10. History and Seed Generator

`shopsphere-sim` generates consistent history for every supporting app without running the services.

```bash
shopsphere-sim history --days 90 --seed 42 --out bundles/seed-42
shopsphere-sim load bundles/seed-42 --anchor now
```

### 10.1 Bundle layout

```
bundles/seed-42/
├── manifest.json            # seed, generator version, counts, time base, fake-secret markers
├── jira/issues.jsonl
├── beacon/alerts.jsonl
├── beacon/transitions.jsonl
├── beacon/samples_1m.jsonl.gz
├── beacon/silences.jsonl
├── humio/events.jsonl.gz
├── ops/changes.jsonl
└── ground_truth.json        # evaluation only, never loaded into any app
```

### 10.2 Generation rules

| Rule | Detail |
|---|---|
| Background changes | About 8 deploys per day across services, plus config and flag changes |
| Incidents | About 120 over 90 days, generated from the same templates as §9 |
| Root-cause mix | `BAD_DEPLOY` 30%, `CONFIG_CHANGE` 15%, `UPSTREAM_DEPENDENCY` 15%, `THIRD_PARTY` 10%, `CAPACITY` 10%, `FEATURE_FLAG` 8%, `DB_MIGRATION` 5%, `DATA_ISSUE` 4%, `INFRA` 3% |
| Consistency | Each incident has matching changes, alerts, auto-tickets, support tickets and log signatures with matching times and IDs |
| Recorded root cause | About 90% of incidents have Jira root-cause fields. About 10% are empty or `UNKNOWN`, as in real teams. |
| Noise | Flapping, duplicate and rarely acknowledged alerts with their auto-tickets |
| Retention fit | Logs cover the last 8 days, metrics rollups 8 days, alerts 30 days, Jira and changes 90 days |
| Determinism | The same seed and generator version produce identical bundles |
| Time anchoring | Timestamps are relative. `--anchor now` shifts them to end just before the current time. |
| Evaluation split | The last 30 days are the default backtest window. Earlier data is history only. |

`load` calls the `/admin/seed` endpoints of jira-local-mcp, humio-log-mcp and beacon-alert-mcp, and loads the change history into `shopsphere-ops`.

---

## 11. Traffic Generator

| Setting | Default |
|---|---|
| Requests per second | 15, with a ±30% wave over 60 minutes |
| Journeys | Browse 60%, add to cart 25%, checkout 10%, sign in 5% |
| Payment methods | Card 80%, wallet 20% |
| Determinism | `SIM_SEED` makes runs repeatable |
| Control | `traffic.set` scenario action and `POST /api/traffic` on `shopsphere-ops` |

Steady traffic gives Beacon and TriageIQ meaningful baselines for rates and velocity.

---

## 12. Running Locally

### 12.1 Port map

| Component | Port |
|---|---|
| TriageIQ API and dashboard | 8000 |
| ShopSphere services | 8080–8089 (see §3) |
| shopsphere-ops | 8090 |
| jira-local-mcp | 8101 |
| humio-log-mcp | 8102 |
| beacon-alert-mcp | 8103 |

All host ports are published to `127.0.0.1` only.

### 12.2 Docker Compose

```bash
cp .env.example .env          # fill in local tokens and secrets; never commit .env
make up                       # docker compose up -d
make seed                     # generate and load history
make scenario NAME=bad-deploy-payments
make down
```

Startup order: humio-log-mcp and jira-local-mcp → ShopSphere services and external-sim → shopsphere-ops → beacon-alert-mcp → TriageIQ → traffic-gen. Compose health checks control the order.

### 12.3 Without Docker

Use `services.local.yaml`. Second instances use port + 100, for example `payments-service-2` on 8186, `orders-service-2` on 8185 and `api-gateway-2` on 8180. A `Procfile` can start everything with one process manager.

---

## 13. Configuration

| Variable | Default | Purpose |
|---|---|---|
| `SHOPSPHERE_ENV` | `demo` | Environment tag |
| `SHOPSPHERE_CATALOG_PATH` | `catalog/services.yaml` | Service catalog |
| `SHOPSPHERE_HUMIO_URL` | `http://humio-log-mcp:8102` | Log shipping target |
| `SHOPSPHERE_HUMIO_INGEST_TOKEN` | none | Ingest token |
| `SHOPSPHERE_LOG_SPOOL_DIR` | `./var/log-spool` | Fallback spool |
| `SHOPSPHERE_CHAOS_ENABLED` | `false` | Enables fault injection. Set to `true` only for demos. |
| `SHOPSPHERE_ADMIN_TOKEN` | none | Required for service `/admin/*` and ops write APIs |
| `SHOPSPHERE_JWT_SIGNING_KEY` | generated at startup if unset | Demo JWT key |
| `SHOPSPHERE_WEBHOOK_URLS` | empty | Optional change-feed push targets |
| `SHOPSPHERE_WEBHOOK_SECRET` | none | Change-feed signing secret |
| `SHOPSPHERE_JIRA_URL` / `SHOPSPHERE_JIRA_TOKEN` | `http://jira-local-mcp:8101` / none | Scenario runner ticket actions |
| `SHOPSPHERE_BEACON_URL` / `SHOPSPHERE_BEACON_TOKEN` | `http://beacon-alert-mcp:8103` / none | Scenario runner acks and silences |
| `TRAFFIC_RPS` | `15` | Base traffic |
| `SIM_SEED` | `42` | Random seed |

An `.env.example` file lists every variable with empty secret values.

URL defaults above are Docker Compose service addresses. When running on the host (§12.3), use `http://127.0.0.1` with the same ports, as the mock apps' own defaults do.

---

## 14. Security

| Area | Control |
|---|---|
| Data | Synthetic only. No real customer data, cards, emails or phone numbers. |
| External calls | None. External providers are simulated by `external-sim`. |
| Admin and chaos | Token-protected, internal network only. Chaos disabled unless explicitly enabled. |
| Secrets | Environment variables only. `.env` git-ignored. Fake secrets in logs are clearly marked for redaction tests. |
| Network | Ports published to `127.0.0.1` only. |
| Dependencies | Versions pinned. Dependency and secret scanning in CI. |

---

## 15. Testing

| Level | Coverage |
|---|---|
| Unit | Cart pricing, reservations, payment idempotency, checkout compensation |
| Contract | OpenAPI-based contracts between services |
| Observability contract | Every service exposes the required metrics, log fields, health and version endpoints |
| Integration | End-to-end checkout through the gateway in Docker Compose |
| Fault engine | Each fault type has the intended effect, expires and is never logged to humio |
| Scenarios | Each scenario produces its expected alerts and tickets. When TriageIQ is running, its `expect` block is checked. |
| History generator | Determinism, cross-app consistency, no ground truth in loaded data |

---

## 16. Workspace Structure

```
github-copilot-workshop/
├── TriageIQ-Technical-Documentation.md
├── Jira-Local-MCP-Technical-Documentation.md
├── Humio-Log-MCP-Technical-Documentation.md
├── Beacon-Alert-MCP-Technical-Documentation.md
├── ShopSphere-Ecommerce-Technical-Documentation.md
├── docker-compose.yml
├── Makefile
├── .env.example
├── .vscode/mcp.json
├── triageiq/
├── jira-local-mcp/
├── humio-log-mcp/
├── beacon-alert-mcp/
└── shopsphere/
    ├── catalog/                 # services.yaml, services.local.yaml
    ├── libs/shopsphere_common/  # logging, metrics, tracing, health, faults, clients
    ├── services/
    │   ├── api-gateway/
    │   ├── users-service/
    │   ├── catalog-service/
    │   ├── cart-service/
    │   ├── inventory-service/
    │   ├── orders-service/
    │   ├── payments-service/
    │   ├── shipping-service/
    │   └── notifications-service/
    ├── external-sim/
    ├── ops/                     # shopsphere-ops: changes, deploys, faults, scenarios, UI
    ├── fault_profiles/          # private: version -> fault mapping
    ├── scenarios/               # scenario YAML files
    ├── sim/                     # shopsphere-sim: history generator and loader
    ├── traffic-gen/
    └── tests/
```

---

## 17. Acceptance Criteria

- [ ] A shopper can browse, add to cart and check out through the gateway.
- [ ] Every service passes the observability contract test.
- [ ] Logs appear in humio-log-mcp, and Beacon scrapes every instance.
- [ ] Deploys, config changes, flags and migrations appear in the change feed with correct times.
- [ ] Every scenario in §9.1 produces its expected symptoms, and no fault injection is visible to TriageIQ.
- [ ] `shopsphere-sim` produces deterministic, consistent bundles and loads them into all supporting apps.
- [ ] The whole environment starts with `make up` and loads history with `make seed`.
