# jira-local-mcp

A local Jira stand-in for **synthetic ShopSphere tickets only**. One process serves Jira-shaped REST, Streamable HTTP MCP, and read-only ticket pages. Both APIs use the same SQLite database. The first run creates three empty projects: `INC`, `SUP`, and `SHOP`.

## Run locally

From this directory, use Python 3.11+ with SQLite FTS5 support. First-time setup:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[test]'
```

Start the app:

```sh
.venv/bin/jira-local-mcp
```

Check `http://127.0.0.1:8101/health`. Interactive REST documentation is at `http://127.0.0.1:8101/docs`. Tickets persist in `./var/jira-local.db` between runs; run from the same directory or set an absolute `JIRA_LOCAL_DB`.

### Create a ticket and find it from Copilot

1. For REST writes, set `JIRA_LOCAL_API_TOKEN` in the server environment **before starting the server**. The workshop's **Start Jira Local MCP** task can also read a single newline-terminated token from `var/rest-api-token` (owner-only permissions). Use the same token in the caller: `JIRA_LOCAL_API_TOKEN` in the shell example below, or `SHOPSPHERE_JIRA_TOKEN` in ShopSphere's local `.env`. Restart ShopSphere Ops after changing its environment. Use a local secret, not a real Jira credential. When the server token is unset, REST writes are rejected.
2. From the caller's shell:

   ```sh
   curl --fail-with-body http://127.0.0.1:8101/rest/api/2/issue \
     -H "Authorization: Bearer $JIRA_LOCAL_API_TOKEN" \
     -H 'Idempotency-Key: demo-checkout-1' \
     -H 'Content-Type: application/json' \
     -d '{"fields":{"project":{"key":"INC"},"issuetype":{"name":"Incident"},"summary":"Checkout requests are timing out","components":[{"name":"payments-service"}],"labels":["demo"]}}'
   ```

3. Open **this project folder** in VS Code. Start `jira-local` from **MCP: List Servers** using the included [MCP configuration](.vscode/mcp.json). In Copilot agent mode, ask: *Use jira_search_issues to find open INC tickets for payments-service.* On a fresh database the ticket is also visible at `http://127.0.0.1:8101/browse/INC-1`.
4. To resolve it via REST:

   ```sh
   curl --fail-with-body http://127.0.0.1:8101/rest/api/2/issue/INC-1/transitions \
     -H "Authorization: Bearer $JIRA_LOCAL_API_TOKEN" \
     -H 'Content-Type: application/json' \
     -d '{"transition":{"name":"Resolved"},"resolution":{"name":"Fixed"},"comment":"Rolled back checkout."}'
   ```

## Implemented

- Seven MCP read tools (search, issue, comments, changelog, links, projects, fields), five opt-in write tools (create, comment, add labels, link, transition), and `jira://projects`, `jira://fields`, `jira://issue/{key}` resources. Use `expand: ["changelog"]` for status history. For a stdio client, use the same executable with `--stdio` and set `JIRA_LOCAL_DB` explicitly.
- REST create/get/edit issues, comments, transitions, links, field metadata, paginated JQL search, health, and HTML browse. `PUT /rest/api/2/issue/{key}` accepts a `fields` object with summary, description, priority, assignee, components, labels, or custom fields. Status changes must use transitions.
- JQL comparisons, `IN`, empty checks, booleans, grouping, ordering, relative/UTC dates and custom fields. `text ~` searches summary and description as an FTS5 phrase; `summary ~` limits it to summary. `startOfWeek()` means Monday at 00:00 UTC. Results are capped at 100 per page.
- SQLite WAL, atomic workflow and audit changes, and idempotent create/comment retries. A repeated idempotency key returns the original result, not a fresh issue snapshot.

### Settings

| Environment variable | Default / effect |
|---|---|
| `JIRA_LOCAL_HOST`, `JIRA_LOCAL_PORT` | `127.0.0.1`, `8101`; keep the service on loopback |
| `JIRA_LOCAL_DB` | `./var/jira-local.db` |
| `JIRA_LOCAL_BASE_URL` | `http://127.0.0.1:8101`; change this as well if changing the published port |
| `JIRA_LOCAL_API_TOKEN` | Unset: REST writes denied. REST reads do not need a token. |
| `JIRA_MCP_ALLOW_WRITES` | `false`; independent of the REST token |
| `JIRA_MCP_TOKEN` | Optional bearer token for all HTTP MCP calls. If set, configure `Authorization: Bearer ...` via a VS Code secret input, not a literal in the workspace. |
| `JIRA_LOCAL_ALLOWED_ORIGINS` | `http://127.0.0.1,http://localhost`; comma-separated **exact** origins (include the port for browser clients on a non-default port) |

### Verify

```sh
.venv/bin/python -m pytest -q
```

Tests use temporary databases and a temporary loopback port. They cover REST-to-MCP visibility with the official SDK client, all three TriageIQ query examples, persistence, workflow history, idempotency, and denied writes.

### Remaining design milestones

Signed webhook delivery with retries/dead letters, ShopSphere `jira/issues.jsonl` bundle import and time anchoring, and authenticated admin seed/reset are **not implemented**. Use polling (`jira_search_issues`) for ingestion in this milestone. Optional Copilot prompts are also deferred. See the [technical design](../Jira-Local-MCP-Technical-Documentation.md) for the full target.
