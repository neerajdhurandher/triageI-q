# TriageIQ — Technical Documentation

> A self-triaging incident pipeline that ingests Jira issues, alerts and logs, removes noise, ranks what is left, and automatically starts an evidence-grounded Root Cause Analysis (RCA) for Critical and Blocker issues.

| | |
|---|---|
| **Status** | Draft v0.1 (design) |
| **Scope** | Incident root-cause correlator + alert-fatigue optimizer, combined |
| **Proposed stack** | Python 3.11+, FastAPI, SQLite (PostgreSQL-ready), scikit-learn, HTMX/React dashboard |
| **Note** | The stack is a proposal. Components are behind interfaces, so it can be swapped. |
| **Demo ecosystem** | [ShopSphere](ShopSphere-Ecommerce-Technical-Documentation.md) (monitored app), [jira-local-mcp](Jira-Local-MCP-Technical-Documentation.md), [humio-log-mcp](Humio-Log-MCP-Technical-Documentation.md), [beacon-alert-mcp](Beacon-Alert-MCP-Technical-Documentation.md), Slack incoming webhook. See [§3.4](#34-demo-ecosystem). |

---

## Table of Contents

1. [Problem Statement](#1-problem-statement)
2. [Goals, Non-Goals and Success Metrics](#2-goals-non-goals-and-success-metrics)
3. [System Overview](#3-system-overview)
4. [Core Concepts and Glossary](#4-core-concepts-and-glossary)
5. [Data Model](#5-data-model)
6. [Ingestion Layer](#6-ingestion-layer)
7. [Normalization](#7-normalization)
8. [Noise Reduction Layer (Alert-Fatigue Optimizer)](#8-noise-reduction-layer-alert-fatigue-optimizer)
9. [Ranking Engine](#9-ranking-engine)
10. [Alerting and Notification](#10-alerting-and-notification)
11. [RCA Engine](#11-rca-engine)
12. [Jira Integration](#12-jira-integration)
13. [Replay Simulator and Backtesting](#13-replay-simulator-and-backtesting)
14. [API Specification](#14-api-specification)
15. [Dashboard / UI](#15-dashboard--ui)
16. [Configuration](#16-configuration)
17. [Security and Privacy](#17-security-and-privacy)
18. [Non-Functional Requirements](#18-non-functional-requirements)
19. [Observability](#19-observability)
20. [Testing Strategy](#20-testing-strategy)
21. [Repository Structure](#21-repository-structure)
22. [Delivery Plan](#22-delivery-plan)
23. [GitHub Copilot Workflow](#23-github-copilot-workflow)
24. [Risks and Mitigations](#24-risks-and-mitigations)
25. [Assumptions and Open Questions](#25-assumptions-and-open-questions)

---

## 1. Problem Statement

On-call teams receive a constant stream of Jira issues, monitoring alerts and error logs. Two problems follow:

1. **Alert fatigue.** Most items are duplicates, flapping alerts, or alerts that historically nobody acted on. Real incidents get buried and responders become desensitized.
2. **Slow RCA.** When a serious incident does occur, engineers spend the first 30–60 minutes manually searching Jira, logs, past incidents and recent deploys or config changes to work out what changed.

**TriageIQ** addresses both in one pipeline:

- It **de-noises** incoming issues (dedupe, clustering, flap detection, actionability scoring).
- It **ranks** what remains with an explainable score.
- For **Critical / Blocker** items it **raises an alert** and **starts an RCA** that gathers evidence from Jira, logs, past incidents, changes and the service dependency graph, then proposes ranked, evidence-linked hypotheses.

### Design principles

| Principle | Meaning |
|---|---|
| **Explainable** | Every score, suppression and hypothesis carries the reasons and evidence that produced it. No black box. |
| **Safe by default** | The system must never suppress a genuine Critical/Blocker. Safety nets override noise rules. |
| **Deterministic core** | Ranking and RCA scoring are rule/statistics based. An LLM is optional and only summarizes collected evidence. |
| **Degrades gracefully** | If a data source is down, the pipeline still runs and flags reduced confidence. |
| **Measurable** | Backtesting and replay quantify noise reduction and RCA accuracy. |

---

## 2. Goals, Non-Goals and Success Metrics

### Goals
- Ingest Jira issues, alerts, logs and change events into one normalized event model.
- Cluster duplicates and suppress noise without hiding real incidents.
- Rank issues with an explainable 0–100 score and a class (Blocker / Critical / High / Normal / Noise).
- Alert on Critical/Blocker and automatically run an RCA.
- Produce an RCA report: timeline, top hypotheses with confidence and linked evidence, suggested actions, likely owner.
- Optionally write the RCA back to Jira as a comment.
- Prove value with replay (noise reduction) and backtest (RCA accuracy) on historical data.

### Non-Goals (v1)
- Auto-remediation or executing fixes.
- Replacing the monitoring system, or acting as the paging system.
- Deep metrics/trace analysis (resource saturation, distributed traces). Only a collector interface is reserved.
- Multi-tenant SaaS operation.

### Success metrics

| Metric | Definition | Target (MVP) |
|---|---|---|
| Noise reduction | `1 - pages_after / pages_before` in replay | ≥ 40% |
| Missed criticals | Real Critical/Blocker incidents suppressed in replay | **0** |
| RCA Top-3 accuracy | True root cause is in the top 3 hypotheses (backtest) | ≥ 60% |
| RCA MRR | Mean reciprocal rank of the true cause | reported |
| Time to first hypothesis | Alert fired → first RCA report available | < 60 s |
| Ingest-to-score latency | p95 event received → score computed | < 5 s |

---

## 3. System Overview

### 3.1 Architecture

```mermaid
flowchart LR
  subgraph Sources
    J[Jira issues]
    A[Alert feed / webhook]
    L[Log store / files]
    D[Deploy + config change feed]
    S[Service catalog + dependencies]
  end

  subgraph Core
    I[Ingestion adapters]
    N[Normalizer + redaction]
    C[Fingerprint + clustering]
    F[Flap + actionability]
    R[Ranking engine]
    G{Class >= Critical?}
    AL[Alert dispatcher]
    RCA[RCA orchestrator]
    DB[(Store)]
  end

  subgraph RCA_Collectors[Evidence collectors]
    EJ[Jira collector]
    EL[Log collector]
    EC[Change collector]
    ED[Dependency collector]
    EH[History matcher]
  end

  Sources --> I --> N --> C --> F --> R --> G
  G -- no --> DIG[Digest / suppress / log]
  G -- yes --> AL
  G -- yes --> RCA
  RCA --> RCA_Collectors --> HR[Hypothesis ranker] --> REP[RCA report]
  REP --> JW[Jira write-back, opt-in]
  REP --> AL
  Core <--> DB
  DB --> UI[Dashboard + API]
```

### 3.2 End-to-end flow for a critical incident

```mermaid
sequenceDiagram
  participant Src as Source (Jira/alert/log)
  participant Ing as Ingestion
  participant Noise as Noise layer
  participant Rank as Ranking
  participant Alert as Alert dispatcher
  participant RCA as RCA engine
  participant Jira as Jira

  Src->>Ing: new issue / alert
  Ing->>Noise: normalized Event
  Noise->>Noise: fingerprint, cluster, flap + actionability
  Noise->>Rank: Event + cluster context
  Rank->>Rank: compute score + class
  alt class is Critical or Blocker
    Rank->>Alert: raise alert (deduped per cluster)
    Rank->>RCA: start RCA(cluster_id)
    RCA->>RCA: collect evidence in parallel
    RCA->>RCA: rank hypotheses
    RCA->>Alert: RCA summary
    RCA->>Jira: comment (if write-back enabled)
  else lower class
    Rank->>Noise: record decision in noise ledger
  end
```

### 3.3 Component responsibilities

| Component | Responsibility |
|---|---|
| Ingestion adapters | Pull/receive raw data from Jira, alerts, logs, changes. Idempotent. |
| Normalizer | Convert to the `Event` schema, redact secrets, canonicalize text. |
| Noise layer | Fingerprint, cluster, detect flapping, score actionability, record suppression decisions. |
| Ranking engine | Compute the explainable score and class. |
| Alert dispatcher | Send deduplicated, rate-limited notifications. |
| RCA orchestrator | Run collectors in parallel, generate and rank hypotheses, build the report. |
| Replay / backtest | Evaluate rules and RCA accuracy on historical data. |
| API + UI | Expose clusters, scores, ledger, RCA reports. |

### 3.4 Demo ecosystem

For the demo and integration tests, TriageIQ monitors **ShopSphere**, a local multi-service shop. Local mock apps take the place of Jira, the log platform and the alerting system. Notifications go to Slack through an incoming webhook.

```mermaid
flowchart LR
  SS[ShopSphere services 8080-8089] -- JSON logs --> H[humio-log-mcp 8102]
  B[beacon-alert-mcp 8103] -- scrape metrics and health --> SS
  B -- auto-tickets --> J[jira-local-mcp 8101]
  OPS[shopsphere-ops 8090] -- deploys, config, flags, faults --> SS
  B -- signed alert webhooks --> T[TriageIQ 8000]
  J -- signed issue webhooks --> T
  OPS -- change feed --> T
  T -- MCP tool calls --> J
  T -- MCP tool calls --> H
  T -- MCP tool calls --> B
  T -- Block Kit message --> SL[Slack incoming webhook]
```

| Component | Port | Design doc | What TriageIQ uses it for |
|---|---|---|---|
| ShopSphere services | 8080–8089 | [ShopSphere](ShopSphere-Ecommerce-Technical-Documentation.md) | The monitored system. Its catalog `shopsphere/catalog/services.yaml` gives tiers, owners, dependencies and Slack routes. |
| shopsphere-ops | 8090 | [ShopSphere §8](ShopSphere-Ecommerce-Technical-Documentation.md#8-ops-control-plane-shopsphere-ops) | Change feed `GET /api/changes`, with an optional signed push |
| jira-local-mcp | 8101 | [jira-local-mcp](Jira-Local-MCP-Technical-Documentation.md) | Issue webhooks, plus MCP tools for issue details, changelog and incident history |
| humio-log-mcp | 8102 | [humio-log-mcp](Humio-Log-MCP-Technical-Documentation.md) | MCP log queries for error signatures, first-seen checks, error rates and traces |
| beacon-alert-mcp | 8103 | [beacon-alert-mcp](Beacon-Alert-MCP-Technical-Documentation.md) | Alert webhooks, plus MCP tools for alert history, ack statistics, silences and metric queries |
| Slack | external | [§10.3](#103-channels) | Critical and Blocker alerts, RCA summaries, resolutions |

**How it connects**
- TriageIQ is an **MCP client** of the three mocks. It uses the MCP Python SDK `Client` over Streamable HTTP at each server's `/mcp` endpoint.
- The same servers can be added to `.vscode/mcp.json`, so Copilot agent mode can query them during development.
- Every source sits behind an adapter interface. A real Jira, CrowdStrike Falcon LogScale (formerly Humio) or alerting system can replace a mock later without changing the core.

**No ground-truth leakage**
- TriageIQ never sees ShopSphere fault injections, scenario `expect` blocks or `ground_truth.json` (see [ShopSphere §8.4](ShopSphere-Ecommerce-Technical-Documentation.md#84-no-ground-truth-leakage)).
- TriageIQ's own backtest (§13) uses the root-cause fields recorded in Jira, as a real organization would.
- `ground_truth.json` is used only by the separate scenario and evaluation tests in ShopSphere.

---

## 4. Core Concepts and Glossary

| Term | Meaning |
|---|---|
| **Event** | A normalized unit of input: a Jira issue/update, an alert, an error log line group, or a change. |
| **Fingerprint** | Stable hash identifying "the same kind of problem" for a service. |
| **Cluster** | Group of events judged to be the same underlying issue. The unit that is ranked, alerted and RCA'd. |
| **Flapping** | Repeated open/close (or fire/clear) transitions in a short window. |
| **Actionability** | Historical likelihood that a human acts on this fingerprint. |
| **Noise ledger** | Audit log of every suppression/merge decision and its reason. |
| **Onset time (t0)** | Earliest event time in a cluster. Anchor for RCA correlation. |
| **Hypothesis** | A candidate root cause with a score, confidence and supporting evidence. |
| **Evidence** | A linked fact: Jira ticket, log signature, deploy/config change, dependency state, past incident. |

---

## 5. Data Model

### 5.1 Entity relationship

```mermaid
erDiagram
  EVENT }o--|| CLUSTER : belongs_to
  CLUSTER ||--o{ SCORE : has
  CLUSTER ||--o{ SUPPRESSION_DECISION : has
  CLUSTER ||--o{ ALERT : triggers
  CLUSTER ||--o{ RCA_RUN : triggers
  RCA_RUN ||--o{ HYPOTHESIS : produces
  HYPOTHESIS ||--o{ EVIDENCE : supported_by
  SERVICE ||--o{ SERVICE_DEPENDENCY : depends_on
  SERVICE ||--o{ EVENT : emits
  SERVICE ||--o{ CHANGE : receives
  HISTORICAL_INCIDENT }o--|| SERVICE : affected
```

### 5.2 Tables

**`events`**
| Column | Type | Notes |
|---|---|---|
| id | text PK | Deterministic: `source:source_id:revision` for idempotency |
| source | text | `jira` \| `alert` \| `log` \| `change` |
| source_id | text | e.g. Jira key |
| service | text | Resolved service name |
| title | text | Redacted |
| body | text | Redacted, truncated |
| normalized_text | text | Canonical form used for fingerprinting |
| severity_raw | text | Source-declared (priority/severity) |
| status | text | open / acked / resolved |
| occurred_at | timestamp | Source time (UTC) |
| ingested_at | timestamp | |
| fingerprint | text | See §8.1 |
| cluster_id | text FK | Nullable until clustered |
| raw_ref | text | Pointer to raw payload (not stored if sensitive) |

**`clusters`**: `id`, `fingerprint`, `service`, `first_seen`, `last_seen`, `event_count`, `state` (open/suppressed/resolved), `current_class`, `current_score`, `parent_cluster_id`.

**`scores`**: `id`, `cluster_id`, `computed_at`, `score`, `class`, `breakdown_json`, `rule_version`.

**`suppression_decisions`**: `id`, `cluster_id`/`event_id`, `decision` (DEDUPED, FLAPPING, LOW_ACTIONABILITY, MAINTENANCE_WINDOW, NONE), `reason`, `rule_version`, `created_at`.

**`services`**: `name` PK, `tier` (0–3), `owner_team`, `owner_contact`, `slo_target`.

**`service_dependencies`**: `service`, `depends_on`, `kind` (sync/async/data), `source` (config/catalog/inferred).

**`changes`**: `id`, `service`, `kind` (deploy/config/migration/feature_flag), `summary`, `author`, `occurred_at`, `ref_url`.

**`historical_incidents`**: `jira_key`, `service`, `severity`, `opened_at`, `resolved_at`, `summary`, `root_cause_category`, `root_cause_text`, `resolution_text`, `linked_change_id`, `embedding_ref`.

**`rca_runs`**: `id`, `cluster_id`, `started_at`, `finished_at`, `status`, `trigger` (auto/manual/update), `collector_status_json`, `report_json`.

**`hypotheses`**: `id`, `rca_run_id`, `type`, `title`, `score`, `confidence`, `rank`, `factors_json`.

**`evidence`**: `id`, `hypothesis_id`, `kind`, `ref` (URL/key/log pointer), `excerpt` (redacted), `occurred_at`, `weight`.

**`alerts`**: `id`, `cluster_id`, `channel`, `sent_at`, `payload_hash`, `reason` (new/escalation/rca_ready/resolved), `delivery_status` (sent/failed/dry_run), `attempts`.

**`backtest_runs`**: `id`, `config_version`, `dataset`, `metrics_json`, `created_at`.

### 5.3 Canonical `Event` JSON

```json
{
  "id": "jira:INC-1423:3",
  "source": "jira",
  "source_id": "INC-1423",
  "service": "payments-service",
  "title": "Checkout returns 500 for card payments",
  "severity_raw": "Blocker",
  "status": "open",
  "occurred_at": "2026-12-01T07:42:11Z",
  "normalized_text": "checkout returns <num> for card payments",
  "fingerprint": "9f2c1a…",
  "labels": ["prod", "checkout"],
  "links": ["INC-1390"]
}
```

---

## 6. Ingestion Layer

All adapters implement one interface and are **idempotent** (re-delivery must not create duplicates).

```python
class SourceAdapter(Protocol):
    name: str
    def fetch(self, since: datetime) -> Iterable[RawRecord]: ...   # polling
    def parse_webhook(self, payload: dict) -> Iterable[RawRecord]: ...  # push (optional)
    def to_event(self, record: RawRecord) -> Event: ...
```

| Adapter | Mode | Demo source (see [§3.4](#34-demo-ecosystem)) | Notes |
|---|---|---|---|
| `JiraAdapter` | Webhook + JQL polling fallback | jira-local-mcp: signed webhooks to `/api/v1/ingest/jira/webhook`, and `jira_search_issues` over MCP | Tracks the `updated` watermark. Reads `jira_get_changelog` for status transitions, which flap detection needs. |
| `AlertAdapter` | Webhook + reconcile polling | beacon-alert-mcp: `beacon.v1` webhooks to `/api/v1/ingest/events`, and `beacon_list_alerts(since=…)` to catch missed deliveries | Fire, resolve and acknowledge events. `beacon_get_alert_history` and `beacon_get_alert_stats` support flap and actionability checks. |
| `LogAdapter` | On-demand queries | humio-log-mcp: `humio_aggregate`, `humio_timechart`, `humio_search_events` over MCP | Pulls windows on demand for RCA, and error-rate summaries for ranking |
| `ChangeAdapter` | Polling + optional webhook | shopsphere-ops: `GET /api/changes?since=`, and optional `shopsphere-ops.v1` pushes to `/api/v1/ingest/events` | Deploys, rollbacks, config changes, feature-flag flips, migrations |
| `CatalogAdapter` | File (YAML) | `shopsphere/catalog/services.yaml` | Service tier, owner, dependencies, Slack route |

- `/api/v1/ingest/events` chooses the parser by the payload `version` (`beacon.v1` or `shopsphere-ops.v1`). It verifies the matching HMAC signature header (`X-Beacon-Signature` or `X-ShopSphere-Signature`) and deduplicates by delivery ID.
- The Jira, log and Beacon adapters share one `McpToolClient` wrapper with per-call timeouts, retries and an optional bearer token.

**Offline/test mode:** every adapter can also read from `fixtures/` (Jira export JSON, sample logs, alert and change files). Unit tests therefore do not need the mock apps running.

**Reliability:** watermark per source, exponential backoff with jitter, dead-letter table for unparseable records, per-adapter health reported in `/health`.

---

## 7. Normalization

Steps applied to every event, in order:

1. **Redaction.** Remove secrets and personal data (see [§17](#17-security-and-privacy)). This runs *before* anything is stored or sent to any model.
2. **Service resolution.** Map the source's component/label/host to a canonical `service` using the catalog. Unknown values go to `unknown` and lower confidence.
3. **Canonical text** (`normalized_text`):
   - lowercase, collapse whitespace
   - replace UUIDs, IPs, hex ids, numbers, timestamps, and paths with placeholders (`<uuid>`, `<ip>`, `<num>`, `<ts>`, `<path>`)
   - strip stack-trace line numbers and memory addresses
4. **Severity mapping.** Map source priorities (Jira `Blocker/Critical/Major/Minor/Trivial`, alert severities) to the internal 0–1 scale (see §9).
5. **Timestamp normalization** to UTC.

For log lines, a lightweight template-mining step (Drain-style, or regex templating for the MVP) groups lines into **error signatures**, which later power "first-seen error" detection in RCA.

---

## 8. Noise Reduction Layer (Alert-Fatigue Optimizer)

### 8.1 Fingerprinting

```
fingerprint = sha1( service | issue_type | normalized_error_signature )
```

Events with equal fingerprints within the dedupe window are merged into one cluster.

### 8.2 Near-duplicate clustering

For events that don't share an exact fingerprint:

- Vectorize `normalized_text` with TF-IDF (n-grams 1–2).
- Same `service`, within `cluster_window` (default 24 h): cosine similarity ≥ `similarity_threshold` (default **0.82**) → same cluster.
- Merge transitively with union-find. The earliest event becomes the cluster anchor (`t0`).

> The embedding approach can replace TF-IDF behind the `Similarity` interface without changing callers.

### 8.3 Flap detection

A cluster is **FLAPPING** when either holds in a sliding window:
- Jira issue status transitions open → resolved → reopened ≥ **3** times in 60 min, or
- an alert fires/clears ≥ **4** times in 30 min.

Flapping clusters are held and summarized in a digest instead of paging, **unless** the safety net applies (§8.5).

### 8.4 Historical actionability

```
actionability(fp) = actioned_count(fp, 30d) / total_count(fp, 30d)
```

An event counts as *actioned* when a human acknowledged it, commented, linked it to an incident, or changed its status. A fingerprint becomes **LOW_ACTIONABILITY** when:

- `total_count ≥ 10`, **and**
- `actionability < 0.05`, **and**
- it has never reached class Critical or above.

### 8.5 Safety nets (override all suppression)

Suppression is **disabled** for a cluster when any of these hold:
- `severity_raw` is Critical/Blocker and the service tier is 0 or 1
- velocity spike (current rate ≥ `spike_multiplier` × baseline, default 10×)
- a recent change touched the service (within the change-proximity window)
- the cluster matches a past incident that was Major or above

This is what keeps "missed criticals = 0".

### 8.6 Suppression outcomes

| Decision | Behavior |
|---|---|
| `DEDUPED` | Merged into a parent cluster; counted, not re-alerted |
| `FLAPPING` | Held; included in a periodic digest |
| `LOW_ACTIONABILITY` | Sent to digest only |
| `MAINTENANCE_WINDOW` | Silenced during a configured window for the service |
| `NONE` | Proceeds to ranking and alerting |

Every decision is written to the **noise ledger** with `reason` and `rule_version`.

---

## 9. Ranking Engine

### 9.1 Formula

Each signal produces `s_i ∈ [0, 1]`. The score is:

```
score = 100 × Σ ( w_i × s_i )          with Σ w_i = 1
```

| Signal `s_i` | Weight `w_i` | Definition |
|---|---:|---|
| Declared severity | 0.30 | Blocker 1.0, Critical 0.85, Major 0.60, Minor 0.30, Trivial 0.10 (max over cluster events) |
| Blast radius | 0.20 | `min(1, tier_weight + 0.05 × min(dependents, 10))`; tier_weight: T0 0.8, T1 0.6, T2 0.4, T3 0.2 |
| Velocity | 0.15 | `z = rate_15m / max(1, baseline_15m)`; `min(1, ln(1+z) / ln(21))` |
| Customer / SLO impact | 0.15 | `max( min(1, slo_burn_rate / 14.4), min(1, customer_tickets / 10) )` |
| Recurrence | 0.10 | Max similarity to historical incidents of severity ≥ Major in the last 90 days, time-decayed |
| Change proximity | 0.10 | `max over changes of exp(-Δt / τ)`, τ = 30 min; ×1.0 same service, ×0.7 upstream |

All weights, thresholds and constants live in configuration (see [§16](#16-configuration)) and are versioned (`rule_version`).

### 9.2 Classes and thresholds

| Class | Condition |
|---|---|
| **Blocker** | score ≥ 85, or hard rule below |
| **Critical** | 70 ≤ score < 85, or hard rule below |
| **High** | 50 ≤ score < 70 |
| **Normal** | 25 ≤ score < 50 |
| **Noise** | score < 25, or suppressed by §8 |

**Hard rules (override the score):**
- Jira priority *Blocker* on a tier-0 service → at least **Critical**
- Safety-net conditions from §8.5 → never below **High**

### 9.3 Explainability

Every score stores `breakdown_json` so the UI can show *why*:

```json
{
  "score": 88.4,
  "class": "Blocker",
  "rule_version": "2026-12-01.1",
  "signals": {
    "severity":        { "value": 1.00, "weight": 0.30, "contribution": 30.0, "why": "Jira priority Blocker on INC-1423" },
    "blast_radius":    { "value": 0.95, "weight": 0.20, "contribution": 19.0, "why": "tier 0, on the checkout path (orders-service, api-gateway)" },
    "velocity":        { "value": 0.78, "weight": 0.15, "contribution": 11.7, "why": "14x baseline in 15m" },
    "impact":          { "value": 0.70, "weight": 0.15, "contribution": 10.5, "why": "SLO burn 10.1x, 3 SUP customer tickets" },
    "recurrence":      { "value": 0.40, "weight": 0.10, "contribution": 4.0,  "why": "similar to INC-1102 (0.71)" },
    "change_proximity":{ "value": 0.92, "weight": 0.10, "contribution": 9.2,  "why": "deploy payments-service 2.14.0 (CHG-000123), 6 min before onset" }
  }
}
```

---

## 10. Alerting and Notification

### 10.1 Trigger
An alert is raised when a cluster's class is **Critical** or **Blocker**.

### 10.2 Rules
- **Dedup per cluster:** at most one alert per `cluster_id` per `renotify_interval` (default 30 min).
- **Re-notify only on:** class escalation (Critical → Blocker), RCA ready, or resolution.
- **Rate limit** per channel to avoid alert storms.
- **Routing:** `owner_team` / `owner_contact` from the service catalog, with a fallback channel.

### 10.3 Channels

**MVP: Slack incoming webhook.** `SlackWebhookNotifier` posts JSON with a `text` fallback and Block Kit `blocks` to `SLACK_WEBHOOK_URL`.
- **Per-team routing:** the catalog's `slack_route` maps to another webhook through `alerting.slack.routes` (see §16). Unmapped services use the default webhook.

**Webhook limits that shape the design:**
- The channel, username and icon are set in the Slack app configuration and cannot be overridden in the payload. Use one webhook per channel.
- The response is plain text (`ok` or an error string) with no message `ts`. TriageIQ therefore cannot thread or edit messages. Each re-notification (escalation, RCA ready, resolved) is a new message that repeats the `cluster_id` and links to the dashboard.
- Webhook messages cannot be deleted, so `dry_run` is the default during development.

**Delivery and safety:**
- 5-second timeout.
- Retry HTTP 429 and 5xx with backoff, honoring `Retry-After`. After `max_retries`, mark the `alerts` row `failed` and record the error.
- Dry-run mode appends payloads to `var/slack-outbox.jsonl` instead of posting, and marks the row `dry_run`.
- Message text is redacted, and Slack control characters (`&`, `<`, `>`) are escaped.
- The webhook URL is a secret. It comes from environment variables and is never logged.

**Other channels:** Teams, email, PagerDuty and Opsgenie stay pluggable `Notifier` implementations for later.

### 10.4 Payload

Internal alert message:

```json
{
  "title": "[BLOCKER] payments-service: Checkout returns 500 for card payments (score 88)",
  "cluster_id": "c_7f3a",
  "service": "payments-service",
  "owner": "team-payments",
  "reason": "new",
  "why": ["Jira priority Blocker on INC-1423", "14x error velocity", "deploy 2.14.0 6 min before onset"],
  "event_count": 37,
  "links": { "dashboard": "http://127.0.0.1:8000/clusters/c_7f3a", "jira": "http://127.0.0.1:8101/browse/INC-1423" },
  "rca_status": "in_progress"
}
```

Rendered for Slack:

```json
{
  "text": "[BLOCKER] payments-service: Checkout returns 500 for card payments (score 88)",
  "blocks": [
    { "type": "header", "text": { "type": "plain_text", "text": "BLOCKER: payments-service (score 88)" } },
    { "type": "section", "text": { "type": "mrkdwn", "text": "*Checkout returns 500 for card payments*\nCluster `c_7f3a` · 37 events · owner `team-payments`" } },
    { "type": "section", "text": { "type": "mrkdwn", "text": "*Why*\n• Jira priority Blocker on INC-1423\n• 14x error velocity\n• Deploy 2.14.0 6 min before onset" } },
    { "type": "context", "elements": [ { "type": "mrkdwn", "text": "RCA: in progress · <http://127.0.0.1:8000/clusters/c_7f3a|Dashboard> · <http://127.0.0.1:8101/browse/INC-1423|INC-1423>" } ] }
  ]
}
```

The RCA-ready message uses the same layout. It shows the top 3 hypotheses with confidence and the first suggested action.

---

## 11. RCA Engine

### 11.1 Trigger
- **Auto:** when a cluster first reaches Critical/Blocker (idempotent per cluster).
- **Re-run:** when substantial new evidence arrives (new events, updated change feed), at most every `rca_refresh_interval` (default 10 min).
- **Manual:** `POST /clusters/{id}/rca/run`.

### 11.2 Stages

```mermaid
flowchart TD
  A[Build incident context: t0, affected services, window] --> B[Run collectors in parallel with timeouts]
  B --> C[Generate candidate causes]
  C --> D[Score + rank hypotheses]
  D --> E[Assemble RCA report]
  E --> F[Publish: UI, alert, Jira comment]
```

### 11.3 Incident context
- `t0` = earliest event time in the cluster
- `window` = `[t0 − lookback, t0 + lookahead]`, default `[−60 min, +15 min]`
- `affected_services` = cluster service plus services that reported related errors

### 11.4 Evidence collectors

Each collector has a timeout and returns `Evidence[]` plus a status (`ok` / `partial` / `failed`). A failed collector lowers report confidence but does not stop the RCA.

| Collector | What it gathers |
|---|---|
| **Jira** | The ticket, description, comments, linked issues, status history |
| **History matcher** | Similar *resolved* incidents (TF-IDF/embedding similarity on summary + description), with their root cause and resolution |
| **Log** | Error signatures in the window; **first-seen** time of each signature vs a 7-day baseline; error-rate change |
| **Change** | Deploys, config changes, migrations, flag flips in `[t0 − lookback, t0]` for affected and upstream services |
| **Dependency** | Upstream services and their own alerts/errors; ordering of failure onset along the dependency path |

### 11.5 Candidate generation

| Candidate type | Source |
|---|---|
| `CHANGE` | A deploy/config/migration/flag change before onset |
| `UPSTREAM_DEPENDENCY` | An upstream service failing earlier than the reported one |
| `LOG_SIGNATURE` | A new or sharply increased error signature |
| `RECURRING` | A match to a past incident with a known cause |

### 11.6 Hypothesis scoring

```
H = Σ ( w_j × f_j )          with Σ w_j = 1
```

| Factor `f_j` | Weight | Definition |
|---|---:|---|
| Temporal proximity | 0.30 | `exp(−max(0, t0 − t_candidate) / τ)` if the candidate precedes `t0`, else 0 (τ = 30 min) |
| Dependency path | 0.20 | 1.0 same service; 0.8 per hop upstream, `0.8^hops` |
| Log first-seen | 0.20 | 1.0 if the signature first appeared in `[t0 − 10 min, t0 + 2 min]` and was absent in the 7-day baseline; scaled down otherwise |
| Historical match | 0.20 | Max similarity to a past incident that has a documented cause |
| Corroboration | 0.10 | `min(1, independent_evidence_sources / 3)` |

**Confidence:**
- Hypotheses are normalized with a temperature softmax into a probability-like share across candidates.
- Confidence is **capped at "Low"** when fewer than 2 independent evidence source types support the top hypothesis, or when a collector failed.
- Labels: High ≥ 0.6, Medium 0.35–0.6, Low < 0.35.

### 11.7 RCA report schema

```json
{
  "cluster_id": "c_7f3a",
  "generated_at": "2026-12-01T07:49:30Z",
  "status": "complete",
  "collector_status": { "jira": "ok", "history": "ok", "log": "ok", "change": "ok", "dependency": "partial" },
  "timeline": [
    { "t": "07:36:02Z", "kind": "change", "text": "Deploy payments-service 2.14.0 (CHG-000123)", "ref": "…" },
    { "t": "07:40:48Z", "kind": "log",    "text": "First seen: TypeError at payments/tokenizer.py:tokenize_card", "ref": "…" },
    { "t": "07:42:11Z", "kind": "jira",   "text": "INC-1423 opened (Blocker)", "ref": "…" }
  ],
  "hypotheses": [
    {
      "rank": 1,
      "type": "CHANGE",
      "title": "Deploy payments-service 2.14.0 introduced a null-handling regression in card tokenization",
      "score": 0.86,
      "confidence": "High",
      "factors": { "temporal": 0.94, "dependency_path": 1.0, "log_first_seen": 1.0, "historical": 0.71, "corroboration": 1.0 },
      "evidence": [
        { "kind": "change", "ref": "CHG-000123", "excerpt": "…" },
        { "kind": "log",    "ref": "logs/payments-service#sig_41", "excerpt": "first seen 07:40:48Z, absent in 7d baseline" },
        { "kind": "history","ref": "INC-1102", "excerpt": "Resolved by rollback of tokenizer change" }
      ]
    }
  ],
  "suggested_actions": [
    "Consider rolling back payments-service to 2.13.4 (matches resolution of INC-1102)",
    "Check null handling in tokenize_card introduced in 2.14.0"
  ],
  "likely_owner": "team-payments",
  "caveats": ["dependency collector partial: beacon_query_metric timed out for orders-service"]
}
```

### 11.8 Optional LLM summarization
- Input is **only** the redacted, structured evidence and hypotheses.
- Output must cite evidence IDs. Claims without a supporting evidence reference are rejected.
- Disabled by default. The deterministic report is always produced first.

---

## 12. Jira Integration

### 12.1 Adapter
A thin `JiraClient` interface hides the differences between Jira backends. The rest of the system only sees `Event`s and `HistoricalIncident`s.

| Implementation | Used for | Transport |
|---|---|---|
| `McpJiraClient` | Demo and integration tests with [jira-local-mcp](Jira-Local-MCP-Technical-Documentation.md) | MCP tools at `JIRA_MCP_URL`, plus signed webhooks |
| `RestJiraClient` | Real Jira later (Cloud or Data Center/Server) | REST API version, authentication and search endpoint handled per flavor |

`ingest.jira.client` selects the implementation (see §16).

### 12.2 Operations

| Purpose | Operation | jira-local-mcp (demo) |
|---|---|---|
| Incoming issues | Webhook for `issue_created` / `issue_updated`, with JQL-based polling as a fallback | Webhooks `jira:issue_created`, `jira:issue_updated`, `comment_created`. Polling with `jira_search_issues`. |
| Issue details | Fetch issue fields, comments, issue links, and changelog (status history) | `jira_get_issue`, `jira_get_comments`, `jira_get_linked_issues`, `jira_get_changelog` |
| History | JQL query for resolved incidents (e.g. by project, issue type, resolved date range) to build `historical_incidents` | `jira_search_issues` with `ingest.jira.jql_incidents` |
| Write-back | Add a comment with the RCA summary (opt-in), optionally add a label such as `triageiq-rca` | `jira_add_comment`, `jira_add_labels` |

### 12.3 Field mapping (configurable)

| Jira | TriageIQ |
|---|---|
| Priority | `severity_raw` |
| Component / label | `service` (via catalog mapping) |
| Created / Updated | `occurred_at` |
| Status category | `status` |
| Resolution / root-cause custom field / final comment | `root_cause_text`, `resolution_text` |
| Issue links | `links` (used for related-incident evidence) |

In jira-local-mcp, the root-cause fields are `customfield_10101` (Root Cause Category), `customfield_10102` (Root Cause), `customfield_10103` (Root Cause Service) and `customfield_10104` (Linked Change ID, for example `CHG-000123`). `customfield_10105` (Source Alert ID) links Beacon auto-tickets to their alert, which helps deduplicate alerts and tickets into one cluster.

### 12.4 Safety
- Read-only by default. Write-back requires `jira.writeback: true` in the TriageIQ config and a credential with comment permission.
- With jira-local-mcp, the server must also run with `JIRA_MCP_ALLOW_WRITES=true`. Otherwise its write tools return `WRITES_DISABLED`.
- `dry_run` mode logs the comment that *would* be posted.
- Credentials via environment variables only, never committed.

---

## 13. Replay Simulator and Backtesting

### 13.1 Replay (noise reduction)

Re-run the noise and ranking rules over historical events in time order, as if live.

| Output | Meaning |
|---|---|
| `pages_before` | Alerts the original setup would have sent |
| `pages_after` | Alerts under the candidate rules |
| `reduction_pct` | `1 − after / before` |
| `missed_critical` | Human-confirmed Critical/Blocker incidents that would *not* have alerted. **Must be 0** |
| `added_delay` | Time added before a real incident alerts |

A rule change can be promoted only if `missed_critical == 0`.

### 13.2 Backtest (RCA accuracy)

**Dataset:** resolved Jira incidents with a documented root cause.

**Procedure (no leakage):** for each incident, run the RCA using only data available *before* its `t0`, and exclude the incident itself from history matching.

**Labeling:** each incident has a root-cause label, either the root-cause category or the linked change/service. A hypothesis is a *hit* when its type and target match the label.

| Metric | Definition |
|---|---|
| Top-1 / Top-3 accuracy | True cause rank ≤ 1 / ≤ 3 |
| MRR | Mean of `1 / rank_of_true_cause` |
| Time to first hypothesis | RCA runtime |
| Classification precision/recall | TriageIQ Critical vs human-labeled severity |

The backtest runs in CI as a **regression gate**: a change that lowers Top-3 accuracy or raises `missed_critical` fails the build.

---

## 14. API Specification

Base path `/api/v1`. JSON throughout.

| Method | Path | Description |
|---|---|---|
| `POST` | `/ingest/jira/webhook` | Receive Jira webhook |
| `POST` | `/ingest/events` | Ingest generic alert/change events |
| `GET` | `/clusters` | List clusters. Filters: `class`, `service`, `state`, `since` |
| `GET` | `/clusters/{id}` | Cluster details, members, score breakdown |
| `GET` | `/clusters/{id}/rca` | Latest RCA report |
| `POST` | `/clusters/{id}/rca/run` | Trigger/re-run RCA |
| `GET` | `/noise/ledger` | Suppression decisions. Filters: `decision`, `since` |
| `POST` | `/replay` | Run replay with a config version |
| `POST` | `/backtest` | Run backtest and return metrics |
| `GET` | `/services` | Service catalog |
| `GET` | `/health` | Liveness and per-adapter status |
| `GET` | `/metrics` | Prometheus metrics |

Authentication: API key header for write and ingest endpoints. Webhooks verify a shared secret or signature.

Errors use a consistent shape:

```json
{ "error": { "code": "invalid_request", "message": "…", "request_id": "…" } }
```

---

## 15. Dashboard / UI

| View | Content |
|---|---|
| **Live triage board** | Clusters ordered by score, class badges, event counts, owner |
| **Cluster detail** | Score breakdown (why), member events, timeline, linked Jira |
| **RCA view** | Ranked hypotheses, confidence, evidence links, suggested actions, collector status |
| **Noise ledger** | What was suppressed and why, with counts and reasons |
| **Impact panel** | Pages avoided, noise reduction %, missed-critical = 0 badge |
| **Backtest results** | Top-1/Top-3 accuracy, MRR, per-incident hit/miss table |

---

## 16. Configuration

A single versioned file (`config/triageiq.yaml`) plus environment variables for secrets.

```yaml
rule_version: "2026-12-01.1"

ingest:
  poll_interval_seconds: 60
  jira:
    client: mcp                       # mcp = jira-local-mcp (demo); rest = real Jira later
    project_keys: ["INC", "SUP"]
    jql_incidents: "project = INC AND issuetype = Incident AND statusCategory = done AND resolved >= -365d"
  alerts:
    reconcile_interval_seconds: 60    # beacon_list_alerts(since=…) catches missed webhooks
  changes:
    poll_interval_seconds: 30         # shopsphere-ops GET /api/changes
  mcp:
    call_timeout_seconds: 10
    max_retries: 2

noise:
  similarity_threshold: 0.82
  cluster_window_hours: 24
  flap:
    jira_transitions: { count: 3, window_minutes: 60 }
    alert_toggles:    { count: 4, window_minutes: 30 }
  actionability:
    window_days: 30
    min_total: 10
    max_ratio: 0.05
  spike_multiplier: 10
  maintenance_windows: []

ranking:
  weights:
    severity: 0.30
    blast_radius: 0.20
    velocity: 0.15
    impact: 0.15
    recurrence: 0.10
    change_proximity: 0.10
  thresholds: { blocker: 85, critical: 70, high: 50, normal: 25 }
  change_tau_minutes: 30

alerting:
  renotify_interval_minutes: 30
  channels: ["slack"]
  slack:
    dry_run: true                     # write to var/slack-outbox.jsonl instead of posting
    default_webhook_env: SLACK_WEBHOOK_URL
    routes:                           # catalog slack_route -> env var holding that channel's webhook URL
      payments: SLACK_WEBHOOK_URL_PAYMENTS
    timeout_seconds: 5
    max_retries: 3
    max_messages_per_minute: 10

rca:
  lookback_minutes: 60
  lookahead_minutes: 15
  refresh_interval_minutes: 10
  collector_timeout_seconds: 20
  weights: { temporal: 0.30, dependency_path: 0.20, log_first_seen: 0.20, historical: 0.20, corroboration: 0.10 }
  llm_summary: false

jira:
  writeback: false
  dry_run: true
```

**Environment variables (never commit values):**

| Variable | Purpose |
|---|---|
| `JIRA_MCP_URL` | jira-local-mcp endpoint, for example `http://127.0.0.1:8101/mcp` |
| `HUMIO_MCP_URL` | humio-log-mcp endpoint, for example `http://127.0.0.1:8102/mcp` |
| `BEACON_MCP_URL` | beacon-alert-mcp endpoint, for example `http://127.0.0.1:8103/mcp` |
| `JIRA_MCP_TOKEN`, `HUMIO_MCP_TOKEN`, `BEACON_MCP_TOKEN` | Optional bearer tokens for the local MCP endpoints |
| `SHOPSPHERE_OPS_URL` | Change feed base URL, for example `http://127.0.0.1:8090` |
| `SHOPSPHERE_CATALOG_PATH` | Service catalog file |
| `JIRA_WEBHOOK_SECRET` | Verifies jira-local-mcp webhooks |
| `BEACON_WEBHOOK_SECRET` | Verifies Beacon webhooks |
| `SHOPSPHERE_WEBHOOK_SECRET` | Verifies optional change-feed pushes |
| `SLACK_WEBHOOK_URL` | Default Slack incoming webhook (secret) |
| `SLACK_WEBHOOK_URL_<ROUTE>` | Optional per-team Slack webhooks |
| `TRIAGEIQ_API_KEY` | Protects write/ingest endpoints |
| `JIRA_BASE_URL`, `JIRA_TOKEN` | Real Jira later (`ingest.jira.client: rest`) |

---

## 17. Security and Privacy

| Area | Control |
|---|---|
| **Secrets** | Only via environment variables or a secret manager. `.env` is git-ignored. Secret scanning in CI. |
| **Redaction** | Applied at ingestion, before storage or any model call. Patterns: API keys/tokens, `Authorization` headers, passwords, private keys, connection strings, emails; optional IP/host masking. |
| **Least privilege** | Read-only Jira credentials by default. Write-back needs explicit opt-in. |
| **Data sharing** | No data leaves the environment by default. An LLM is off by default. If enabled, only redacted structured evidence is sent, to an approved endpoint. |
| **Auditability** | The noise ledger, score breakdowns and RCA reports are persisted. All write-backs are logged. |
| **Retention** | Configurable retention for events and RCA artifacts, and raw payloads are not stored when they may contain sensitive data. |
| **API protection** | API key on write/ingest, webhook signature verification, request size limits, input validation. |

---

## 18. Non-Functional Requirements

| Category | Requirement |
|---|---|
| Performance | p95 ingest→score < 5 s; first RCA report < 60 s; ≥ 100 events/s sustained for MVP |
| Reliability | Idempotent ingestion, retries with backoff, dead-letter handling, graceful degradation when collectors fail |
| Scalability | Stateless API/workers; SQLite for MVP, PostgreSQL migration path; queue between ingest and processing |
| Determinism | Same inputs and `rule_version` produce the same scores and ranking |
| Maintainability | Interfaces for adapters, similarity, notifiers, collectors; rule config versioned |
| Portability | Runs fully offline from fixtures for demos and tests |

---

## 19. Observability

- **Structured logs** with `request_id` and `cluster_id` correlation.
- **Metrics:** `events_ingested_total{source}`, `events_suppressed_total{decision}`, `clusters_by_class`, `alerts_sent_total{channel,status}`, `rca_duration_seconds`, `collector_failures_total{collector}`, `ingest_to_score_seconds`.
- **Health:** `/health` shows each adapter's last successful sync and lag.
- **Self-monitoring alert:** notify when ingestion lag or collector failure rate exceeds a threshold, so TriageIQ's own blind spots are visible.

---

## 20. Testing Strategy

| Level | Approach |
|---|---|
| **Unit** | Normalization/redaction, fingerprinting, similarity, flap detection, scoring signals, hypothesis factors |
| **Property-based** | Normalization is idempotent. Redaction never leaves a known secret pattern. Scores stay within [0, 100]. |
| **Golden/fixture** | Fixed event sets produce expected clusters, classes and RCA hypotheses |
| **Contract** | Jira adapter against recorded responses for Cloud and Data Center shapes. MCP adapters against in-process jira-local-mcp, humio-log-mcp and beacon-alert-mcp servers. Webhook parsers against signed sample payloads. |
| **Integration** | Ingest → score → alert → RCA end-to-end on fixtures |
| **Scenario (demo ecosystem)** | Run ShopSphere scenarios against the mock apps and check TriageIQ's outcome against each scenario's `expect` block, outside TriageIQ |
| **Safety** | Dedicated tests that safety nets prevent suppressing real criticals |
| **Backtest gate** | CI fails if Top-3 accuracy drops or `missed_critical > 0` |

**Fixture set (to create early):** a noisy week of duplicate/flapping alerts, a clear deploy-caused outage, an upstream-dependency outage, a recurring incident, and an incident with a failed collector.

---

## 21. Repository Structure

```
triageiq/
├── README.md
├── COPILOT_USAGE.md              # Agent-mode prompts + code-review fixes (hackathon evidence)
├── .github/
│   ├── copilot-instructions.md   # Conventions for Copilot
│   └── workflows/ci.yml          # lint, tests, backtest gate
├── config/
│   └── triageiq.yaml
├── fixtures/
│   ├── jira/                     # issue + incident exports
│   ├── logs/
│   ├── changes/
│   └── catalog/services.yaml
├── src/triageiq/
│   ├── ingest/                   # jira.py, alerts.py (Beacon), logs.py (Humio), changes.py (shopsphere-ops), catalog.py, mcp_client.py, webhooks.py
│   ├── normalize/                # redact.py, canonical.py, severity.py
│   ├── noise/                    # fingerprint.py, cluster.py, flap.py, actionability.py, ledger.py
│   ├── ranking/                  # signals.py, score.py, classify.py
│   ├── alerting/                 # dispatcher.py, notifiers/ (slack_webhook.py, dry_run.py)
│   ├── rca/
│   │   ├── orchestrator.py
│   │   ├── collectors/           # jira.py, history.py, logs.py, changes.py, dependency.py
│   │   ├── candidates.py
│   │   ├── scoring.py
│   │   └── report.py
│   ├── replay/                   # simulator.py
│   ├── backtest/                 # runner.py, metrics.py
│   ├── store/                    # models.py, repo.py, migrations/
│   ├── api/                      # routes, auth, schemas
│   └── ui/                       # templates or frontend
└── tests/
    ├── unit/
    ├── integration/
    ├── safety/
    └── backtest/
```

---

## 22. Delivery Plan

| Phase | Deliverable | Exit criteria |
|---|---|---|
| **0. Foundations** | Repo, config loader, `Event` model, store, fixtures, CI | Tests run in CI |
| **1. Ingest + normalize** | Jira (fixture + live) and log adapters, redaction, canonical text | Fixture events normalize correctly, no secrets pass redaction tests |
| **2. Noise layer** | Fingerprint, clustering, flap, actionability, ledger | Duplicate/flapping fixtures cluster and suppress with recorded reasons |
| **3. Ranking** | Signals, score, classes, explainable breakdown | Golden tests for class assignment, safety-net tests pass |
| **4. Alerting** | Dispatcher with dedupe and rate limit | One alert per cluster, re-notify only on escalation |
| **5. RCA engine** | Collectors, candidates, scoring, report | Deploy-caused fixture ranks the correct change first |
| **6. Replay + backtest** | Simulator and metrics | Reports noise reduction and Top-3 accuracy, `missed_critical = 0` |
| **7. API + dashboard** | Endpoints and views | Demo flow works end-to-end offline |
| **8. Stretch** | Jira write-back, LLM summary, GitHub Action, metrics collector | Each behind a feature flag |

**Smallest demoable slice** (if time is tight): Jira fixtures → cluster → score → one alert → RCA with the change and history collectors → report page, plus the replay numbers.

---

## 23. GitHub Copilot Workflow

Hackathon constraints to satisfy and show: a **real backlog item**, **confirmed scope**, **agent mode used**, and **Copilot code review requested** before judging.

### 23.1 Backlog item and scope (fill in)
- **Backlog item:** _link/ID, e.g. "Reduce on-call noise and speed up RCA"_
- **In scope:** noise layer, ranking, alerting, RCA with Jira + logs + changes + history, replay/backtest
- **Out of scope:** auto-remediation, general metrics/trace analysis (only targeted `beacon_query_metric` calls and log-based traces are used), multi-tenancy
- **Qualifying constraints:** agent mode used for implementation, Copilot code review requested on the PR

### 23.2 Setup
1. Add `.github/copilot-instructions.md` with: stack, module boundaries, "deterministic core", redaction-before-storage rule, test-first expectations, no secrets in code.
2. Create fixtures before coding so each stage has a test target.

### 23.3 Agent-mode prompt sequence

| Stage | Example prompt |
|---|---|
| Plan | "Read the technical documentation. Propose a task breakdown for phases 0–3 and the interfaces needed. Don't write code yet." |
| Foundations | "Create the project skeleton, config loader, Event model and SQLite store per sections 5 and 16. Add unit tests." |
| Normalize | "Implement redaction and canonical text per section 7, with property-based tests for idempotency and secret removal." |
| Noise | "Implement fingerprinting, TF-IDF clustering, flap detection and the noise ledger per section 8, using the fixtures." |
| Ranking | "Implement the score and class per section 9 with a breakdown JSON, and golden tests including safety-net cases." |
| RCA | "Implement the collectors, candidate generation and hypothesis scoring per section 11 and make the deploy-caused fixture rank the change first." |
| Backtest | "Implement replay and backtest per section 13 and add a CI gate for Top-3 accuracy and missed_critical." |

### 23.4 Code review
- Open a PR for each major phase and **request Copilot code review**.
- Triage each comment: fix, or reply with a reason. Record 2–3 notable fixes in `COPILOT_USAGE.md`.
- Ask Copilot to review specifically for: unsafe suppression paths, secrets in logs, timezone bugs, and non-determinism in scoring.

### 23.5 Evidence for judges (`COPILOT_USAGE.md`)
Agent-mode sessions and prompts used, the code review comments received and how they were resolved, and test/backtest results.

---

## 24. Risks and Mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| Suppressing a real incident | High | Safety nets (§8.5), `missed_critical = 0` replay gate, tier/severity overrides |
| Poor service mapping | Medium | Catalog with explicit mappings, `unknown` bucket lowers confidence, surfaced in UI |
| Sparse or messy historical Jira data | Medium | Offline fixtures, field-mapping config, skip incidents without documented cause in backtest |
| Misleading RCA | High | Evidence-linked hypotheses, confidence caps, caveats, "suggested", never auto-remediate |
| Log volume / slow queries | Medium | Windowed queries, collector timeouts, partial results with a status flag |
| Secrets in logs reaching storage/LLM | High | Redaction at ingestion, tests, LLM off by default |
| Alert storms from the system itself | Medium | Per-cluster dedupe, rate limit, renotify rules |
| Overfitting rules to the backtest set | Medium | Hold-out incidents, report per-incident results, keep rules simple and explainable |
| No live Jira/log access during the demo | Medium | Local demo ecosystem (§3.4), plus full offline fixture mode |

---

## 25. Assumptions and Open Questions

**Assumptions**
- Jira exposes priority, component/label, links, comments and changelog for incidents.
- Services can be mapped from Jira components/labels or alert metadata.
- A change feed (deploy/config events) can be provided as a webhook, file or API.
- Logs can be queried by service and time window.

**Decided for the demo** (see [§3.4](#34-demo-ecosystem))

| Question | Demo answer |
|---|---|
| Jira | jira-local-mcp, projects `INC`, `SUP`, `SHOP`, with root-cause custom fields |
| Log backend | humio-log-mcp, a LogScale-style local mock |
| Alerts | beacon-alert-mcp with a deliberately noisy legacy rule pack |
| Change events | shopsphere-ops change feed |
| Service catalog and ownership | `shopsphere/catalog/services.yaml` |
| Notification channel | Slack incoming webhook |
| How root cause is recorded | Jira custom fields `customfield_10101`–`customfield_10104` |

**Open questions** (for a real deployment)
1. Which real Jira flavor and version (Cloud vs Data Center/Server), and which auth method?
2. Which real log backend (LogScale, Loki, Elasticsearch, Splunk, other)?
3. Where do real deploy/config change events come from?
4. Is there an existing service catalog or ownership source (e.g. `CODEOWNERS`)?
5. Is a Slack workspace and incoming-webhook app approved, and which channels?
6. Is any external LLM approved for use, and with what data restrictions?
7. How is root cause recorded in the real Jira (custom field, resolution text, linked change)?
8. Final stack confirmation (Python/FastAPI proposed).
