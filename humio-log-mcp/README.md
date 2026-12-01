# humio-log-mcp

A local store for **synthetic ShopSphere logs**. ShopSphere sends structured batches over HTTP;
Beacon can query counts over REST, and TriageIQ or Copilot can investigate the same events over MCP.
Events persist in SQLite (WAL + FTS5). No CrowdStrike account or external service is needed.

## Run locally

From this directory, use Python 3.11+ with SQLite FTS5 support. If your `python3` is older,
substitute the path to a newer interpreter in the first command.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
export HUMIO_INGEST_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export HUMIO_QUERY_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(32))')"
humio-log-mcp
```

In another terminal, `curl -fsS http://127.0.0.1:8102/health` checks readiness.
The ingest and query examples below need the **same token values** as the server. For a
single-shell demo, set the variables once, launch `humio-log-mcp &`, then run:

```sh
curl -fsS http://127.0.0.1:8102/api/v1/ingest/humio-structured \
  -H "Authorization: Bearer $HUMIO_INGEST_TOKEN" -H 'Content-Type: application/json' \
  -d "[{\"tags\":{\"repo\":\"shopsphere\",\"service\":\"payments-service\",\"env\":\"demo\"},
        \"events\":[{\"timestamp\":\"$(date -u +%FT%TZ)\",\"attributes\":{
          \"host\":\"payments-1\",\"version\":\"1.0\",\"logger\":\"demo\",\"level\":\"ERROR\",
          \"event.kind\":\"app\",\"message\":\"Demo checkout timed out\",\"error.type\":\"TimeoutError\",
          \"error.message\":\"Demo timeout\",\"error.location\":\"payments:checkout\"}}]}]"

curl -fsS http://127.0.0.1:8102/api/v1/repositories/shopsphere/query \
  -H "Authorization: Bearer $HUMIO_QUERY_TOKEN" -H 'Content-Type: application/json' \
  -d '{"queryString":"#service=payments-service level=ERROR | count()","start":"5m","end":"now"}'
```

On an empty database the first response has `accepted: 1`; the second has `rows: [{"_count": 1}]`.
For a locally running ShopSphere, set `SHOPSPHERE_HUMIO_URL=http://127.0.0.1:8102` and
`SHOPSPHERE_HUMIO_INGEST_TOKEN` to the server's ingest token in the **ShopSphere process**.
Only use synthetic data: there is no ingest redaction in this version.

## Use from VS Code

Open **this directory** as the workspace. With the service running, start `humio-log` from
**MCP: List Servers**. The included [MCP configuration](.vscode/mcp.json) connects to
`http://127.0.0.1:8102/mcp`. Try: *“Count payments-service errors in the last five minutes,
then show the first matching event.”* The server exposes eight read-only tools:

| Tool | Purpose |
|---|---|
| `humio_search_events` | Time-ordered matching events, default limit 200 |
| `humio_aggregate` | Counts, grouping, min/max/avg, time charts |
| `humio_timechart` | UTC buckets, optionally split by a series field |
| `humio_get_event` | Lookup by supplied or server-generated `event_id` |
| `humio_get_context` | Anchor and neighbors on the same host, service or trace |
| `humio_get_trace` | Chronological path, services, first error in the returned path |
| `humio_list_fields` | Field names, types and examples observed in a window |
| `humio_list_repositories` | Available repositories (currently `shopsphere`) |

JSON resources: `humio://repositories`, `humio://repository/shopsphere/schema`, and
`humio://event/{id}`. If using `HUMIO_MCP_TOKEN`, configure an `Authorization: Bearer ...`
header using a VS Code password input or environment reference; never save the token in source.

## Query and ingest behavior

- Filter by tag or dotted field, `=`, `!=`, numeric comparisons, `*` wildcards, quoted
  FTS phrases, `and` (including adjacent predicates), `or`, `not`/`!`, and parentheses.
  An empty filter or `*` matches all events in the window. Examples:

  ```text
  event.kind=deploy or event.kind=config
  level=ERROR | groupBy([error.type,error.location], function=[count(),min(@timestamp)])
  event.kind=dependency dependency.outcome!=success | groupBy([#service,dependency.name], function=[count(),min(@timestamp)])
  level=ERROR | timeChart(span=1m, function=count())
  ```

- Windows are inclusive; use epoch milliseconds, ISO-8601 with timezone, `now`, or
  lookbacks such as `15m`. Buckets are aligned to the Unix epoch; empty buckets are omitted.
- Ingest accepts up to 5,000 events / 5 MiB. Validation is per event; error indexes count
  from zero across **all** groups. Duplicate event IDs are ignored, not counted as rejected.
- Query limits: 8-day windows, 1,000 returned events, 10,000 aggregate rows. Check
  `truncated` before treating results as complete. `scanned_events` for CQL is the number of
  repository events in the window **before** the filter; if that exceeds the scan budget,
  the query fails with `LIMIT_EXCEEDED` rather than reporting a partial count.
- Storage defaults to `./var/humio-local.db`. A background worker prunes expired events
  and their FTS entries in batches. `/health` includes logical database size, oldest event
  timestamp and accepted events during the last complete UTC minute.

## Configuration

| Variable | Default |
|---|---|
| `HUMIO_INGEST_TOKEN`, `HUMIO_QUERY_TOKEN` | Required and distinct |
| `HUMIO_MCP_TOKEN` | Unset (loopback only); if set, must be distinct |
| `HUMIO_LOCAL_HOST`, `HUMIO_LOCAL_PORT` | `127.0.0.1`, `8102` (non-loopback binds rejected) |
| `HUMIO_LOCAL_DB` | `./var/humio-local.db` |
| `HUMIO_RETENTION_DAYS` | `8` (must exceed 7) |
| `HUMIO_MAX_SCAN_EVENTS`, `HUMIO_QUERY_TIMEOUT_SECONDS` | `2000000`, `10` |
| `HUMIO_ALLOWED_ORIGINS` | `http://127.0.0.1,http://localhost` (MCP origin allowlist) |

## Status and tests

This first implementation covers the investigation examples in the [technical design](../Humio-Log-MCP-Technical-Documentation.md),
not full CQL. Regular expressions, `in()`, `top`, sorting/projection pipelines, percentiles,
seed-bundle loading, admin endpoints and ingest redaction are not implemented. Field lists
are derived on demand, not from a materialized catalog. No production throughput or p95
latency claim has been made.

Run `python -m pytest -q` from the activated environment. Tests use temporary databases,
including an official MCP SDK client talking to a real server on an ephemeral loopback port.
