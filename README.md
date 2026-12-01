# TriageIQ

An incident desk for ShopSphere. TriageIQ turns Jira snapshots into ranked clusters, groups exact duplicates, explains each score, and opens an evidence report for Critical/Blocker clusters. Notifications stay local unless you explicitly enable Slack delivery. The app never writes to the three MCP servers, calls an LLM, or executes remediation.

## Run the offline demo

Run all commands from this directory. Use Python **3.11+** (`python3.15` on the workshop machine).

```sh
python3.15 -m venv .venv
.venv/bin/python -m pip install -e '.[test]'
.venv/bin/triageiq --db var/demo.db demo
.venv/bin/triageiq --db var/demo.db serve
```

Open [the triage board](http://127.0.0.1:8000/). Select the payments incident to inspect its score, priority override, Jira events, deploy hypotheses, caveats, and dry-run alert. The notification stays in SQLite. Re-running `demo` does not duplicate records. Stop the foreground server with Ctrl+C; `serve --port 8001` uses an alternate port.

```sh
.venv/bin/triageiq replay
.venv/bin/python -m pytest -q
```

Replay loads the synthetic incidents into a fresh temporary database and compares the resulting notified clusters to [explicit baseline and critical labels](fixtures/replay-labels.json). The three-ticket demo expects two clusters, one page instead of three, and no missed labelled critical. This is a fixture regression check, **not** a production performance or accuracy claim.

## Live local integrations

```sh
export SHOPSPHERE_CATALOG_PATH=../shopsphere/catalog/services.yaml
.venv/bin/triageiq sync
.venv/bin/triageiq evidence payments-service
.venv/bin/triageiq serve
```

The default live DB is `var/triageiq.db`. Demo and live data cannot be imported into the same DB. The bundled small catalog is for standalone use; select the ShopSphere catalog for full service coverage. Each command reads [versioned ranking settings](config/triageiq.yaml).

| Source | Default MCP endpoint | Read operation |
|---|---|---|
| Jira | `http://127.0.0.1:8101/mcp` | `jira_search_issues` for `INC` and `SUP`, keyset-paged with an inclusive saved `updated` watermark. Only triage fields are requested. |
| Humio | `http://127.0.0.1:8102/mcp` | `humio_aggregate` for ERROR counts and earliest observed time per error type/location; no raw log bodies. |
| Beacon | `http://127.0.0.1:8103/mcp` | `beacon_list_alerts` for episodes starting on the service in the incident window. |

`sync` is a **one-shot** operation: import Jira updates, then query Humio and Beacon concurrently for each open, mapped Critical/Blocker cluster. Repeat it to refresh. `sync-jira` only does the import. `evidence SERVICE [--at ISO_TIMESTAMP]` queries an individual window, even with no Jira issues. No live evidence is manufactured if a source is empty. Failed collectors are marked, other evidence is kept, and a partial sync returns a nonzero exit code. The board reports last operations, not ongoing connectivity.

Override endpoints using `JIRA_MCP_URL`, `HUMIO_MCP_URL`, or `BEACON_MCP_URL`; optional corresponding `*_MCP_TOKEN` variables set bearer auth. Only use trusted endpoints. No REST, ingest, or write tokens are needed with the workshop defaults. No service is started on your behalf.

## Send an incident and its RCA to Slack

1. In [your Slack apps](https://api.slack.com/apps), select an approved app for your workspace. Enable **Incoming Webhooks**, choose **Add New Webhook to Workspace**, then authorize the conversation that should receive incident details. Slack fixes the destination when the webhook is installed; TriageIQ cannot choose a different channel or recipient when sending.
2. Set `SLACK_WEBHOOK_URL` in the terminal running TriageIQ. It is a secret: do not paste it in chat, source code, or a command that goes into shell history. For macOS **zsh**, enter the following, then paste the URL at the hidden prompt:

   ```zsh
   read -rs 'SLACK_WEBHOOK_URL?Slack incoming webhook URL: '; echo
   export SLACK_WEBHOOK_URL
   ```

3. From this directory, choose the operation:

   ```sh
   # Live Jira: import, collect Humio/Beacon evidence, then send one combined message per eligible cluster.
   .venv/bin/triageiq sync --send-slack

   # One known incident: use its cluster ID from the dashboard URL. Omit --send to preview.
   .venv/bin/triageiq --db var/demo.db notify-slack CLUSTER_ID
   .venv/bin/triageiq --db var/demo.db notify-slack CLUSTER_ID --send
   ```

Only **open clusters classified Critical or Blocker by TriageIQ** with an RCA are eligible. Each message contains Jira keys, summary, service, owner, onset, score, available hypotheses with confidence and evidence references, and a suggested check. Missing hypotheses and failed evidence collectors are identified; raw logs, Jira descriptions, and credentials are not included. Fixture notifications are explicitly labelled **DEMO**.

`sync` without `--send-slack`, `sync-jira`, `demo` and `replay` still make **no Slack requests**, even with the variable set. Delivery is once per cluster in that database, not once per sync. Check **Notification outbox** on the incident for the result. A Slack `200 ok` is recorded as `sent`; rejected deliveries can be retried after correcting the problem. Rate limits and server errors receive bounded backoff. On a lost acknowledgement (`unconfirmed`), or an interrupted process (`sending`), check the channel: the app will not blindly post again. Slack webhooks do not return a message permalink.

## What this increment covers

- Redact Jira text before storage; normalize timestamps to UTC and canonicalize dynamic text for fingerprinting. Service resolution uses catalog components, names, then labels. Unmapped issues do not merge across keys.
- Group same-service exact fingerprints within a 24-hour rolling window and keep same-service revisions of a Jira issue together. Redelivery of an existing revision is a no-op; distinct merged events are still scored and audited.
- Score declared severity, catalog blast radius, observed velocity, support-ticket count, and known pre-onset changes. Missing signals have explicit zero contributions. Hard rules can raise a class without altering the numerical score.
- Record one first-entry notification and RCA per **open** Critical/Blocker cluster. Fixture change hypotheses consider same-service and direct upstream changes preceding onset. Their confidence is capped at Low. Live Humio/Beacon observations are context, not proof of cause.
- Read-only API: `/api/v1/clusters` (`class`, `service`, `state` filters), `/api/v1/clusters/{id}`, `/api/v1/clusters/{id}/rca`, `/api/v1/noise/ledger` (`decision` filter), `/api/v1/services`, `/api/v1/health`. Interactive docs at `/docs`.

**Next milestones:** signed webhook ingestion and continuous reconciliation (including Beacon as a primary event source); live ShopSphere change feed; near-duplicate, flap and actionability rules; historical matching and first-seen baselines; per-team Slack routing and escalation/recovery notifications; retention and full RCA backtesting. See the [technical design](../TriageIQ-Technical-Documentation.md). This loopback-only workshop app is not a production paging system.
