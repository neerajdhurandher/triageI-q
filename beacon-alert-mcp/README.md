# Beacon Alert MCP

Beacon monitors the local ShopSphere demo. This first milestone connects real
scrapes and readiness probes to persistent alert episodes, REST, and five
read-only MCP tools. It does not send notifications or create tickets.
See the [full design](../Beacon-Alert-MCP-Technical-Documentation.md) for the intended system.

## Run locally

From this directory, with Python 3.11+:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[test]'
BEACON_CATALOG_PATH=../shopsphere/catalog/services.local.yaml .venv/bin/beacon-alert-mcp
```

Use the [host catalog](../shopsphere/catalog/services.local.yaml) for ShopSphere processes or published
Docker ports on the same machine. The default [Compose catalog](../shopsphere/catalog/services.yaml)
uses Docker network hostnames. Start ShopSphere for healthy targets; if a service is
offline, Beacon records the failure rather than substituting demo data. Virtual
aliases are skipped so `external-sim` is probed only once.

- Open [the alert list](http://127.0.0.1:8103/alerts), or inspect [target health](http://127.0.0.1:8103/health).
- `curl 'http://127.0.0.1:8103/api/v1/alerts?status=firing&limit=10'` returns the newest episodes and a `next_cursor`.
  Pass the cursor with the same filters for the next page. Use `GET /api/v1/alerts/{id}` for transitions.
- `GET /api/v1/rules` lists validated definitions and versions; `GET /metrics` exposes Beacon's own target counts.
- For Copilot, open **this directory** as the VS Code workspace. With Beacon running,
  start the `beacon-alert` connection from [`.vscode/mcp.json`](.vscode/mcp.json).
  Try: **List firing shipping-service alerts and show the latest episode's transitions.**
- Stop the server with Ctrl+C. Run the tests with `.venv/bin/python -m pytest -q`.
  The tests use temporary databases and simulated scrape targets; no running ShopSphere is required.

## What this version monitors

The [starter legacy pack](rules/legacy-noisy.yaml) contains three per-instance rules:

| Alert | Condition |
|---|---|
| `ServiceHealthCheckFailed` | `/health/ready` returns non-2xx or fails within a 2-second timeout |
| `ShippingDiskUsageHigh` | Shipping's `disk_usage_ratio{mount="/"}` exceeds 0.70 |
| `NotificationsQueueBacklog` | `notification_queue_depth` exceeds 10 |

On each tick Beacon scrapes `/metrics` and probes `/health/ready` independently.
The `up` field reflects scrape success; `ok` reflects readiness. Both are `null`
until the first tick completes. No redirects are followed.

Thresholds support `last`, equality label matchers and a lookback window. If several
series match one rule on an instance, Beacon uses the highest value at the latest
matching scrape. Once the cached value expires, missing data cannot resolve a firing
alert. Per-instance health rules fire on one failed probe and clear on one success.
Both rule types support `for` and `keep_firing_for`. Unsupported rule fields fail at startup.

SQLite stores episode IDs, rule versions, stable fingerprints and transitions.
Repeated evaluations of one firing condition update the same episode. After
recovery the next firing gets a new ID with the same fingerprint. Readiness
snapshots and latest gauge samples are in memory, not historical time series.

## MCP and configuration

Streamable HTTP is at `http://127.0.0.1:8103/mcp`. Tools: `beacon_list_alerts`,
`beacon_get_alert`, `beacon_list_rules`, `beacon_get_rule`, `beacon_get_health_status`.
Resources: `beacon://rules`, `beacon://rule/{id}`, `beacon://alert/{id}`.

| Variable | Default |
|---|---|
| `BEACON_HOST` / `BEACON_PORT` | `127.0.0.1` (loopback only) / `8103` |
| `BEACON_DB` | `var/beacon.db` |
| `BEACON_CATALOG_PATH` | `../shopsphere/catalog/services.yaml` |
| `BEACON_RULES_DIR` / `BEACON_RULE_PACK` | `rules` / `legacy-noisy` |
| `BEACON_SCRAPE_INTERVAL` | `15s` (positive integer followed by `s`, `m`, or `h`) |
| `BEACON_ALLOWED_ORIGINS` | `http://127.0.0.1,http://localhost` |
| `BEACON_MCP_TOKEN` | Unset. If set, MCP clients must send `Authorization: Bearer <token>`. |

Paths are relative to the working directory. Run one Beacon process per database.
Only trusted local files configure scrape destinations. REST and MCP are read-only.

## Next milestones

1. Store raw samples and minute rollups; add rates, ratios, histogram quantiles,
   absence detection, metric queries and the rest of the noisy rule pack.
2. Add acknowledgements, silences, history/statistics queries, reload and seed support.
3. Integrate Humio log counts, the signed TriageIQ webhook outbox and Jira ticket lifecycle.
