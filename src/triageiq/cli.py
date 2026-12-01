import argparse
import asyncio
import json
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import uvicorn

from .api import create_app
from .config import load_config
from .demo import load_demo, replay
from .evidence import collect_window
from .jira import sync_jira
from .mcp_client import SourceError
from .slack import SlackError, notify, webhook_path
from .store import Store


def has_failure(window: dict) -> bool:
    return any(window[k]["status"] == "failed" for k in ("humio", "beacon"))


async def sync_all(store: Store, slack_path: str | None = None) -> tuple[dict, bool]:
    result = await sync_jira(store)
    reports = {}
    deliveries = {}
    failed = False
    for cluster in store.clusters(state="open"):
        if cluster["class"] not in ("Critical", "Blocker"):
            continue
        if cluster["service"] != "unknown":
            window = await collect_window(cluster["service"], datetime.fromisoformat(cluster["first_seen"]),
                                          store.rules.lookback_minutes)
            store.save_evidence(window, cluster["id"])
            reports[cluster["id"]] = {k: window[k]["status"] for k in ("humio", "beacon")}
            failed |= has_failure(window)
        if slack_path is not None:
            cid = cluster["id"]
            try:
                deliveries[cid] = await asyncio.to_thread(notify, store, cid, slack_path)
            except (SlackError, ValueError) as exc:
                deliveries[cid] = {"error": str(exc)}
                failed = True
    summary = {"jira": asdict(result), "reports": reports}
    if slack_path is not None:
        summary["slack"] = deliveries
    return summary, failed


def main() -> None:
    parser = argparse.ArgumentParser(prog="triageiq")
    parser.add_argument("--db", type=Path, default=Path("var/triageiq.db"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="import synthetic fixtures idempotently")
    commands.add_parser("sync-jira", help="read new or updated Jira issues once over MCP")
    sync = commands.add_parser("sync", help="sync Jira, then enrich open Critical/Blocker reports from Humio and Beacon")
    sync.add_argument("--send-slack", action="store_true", help="deliver one issue and RCA summary per open critical cluster")
    slack = commands.add_parser("notify-slack", help="preview a cluster's Slack message, or explicitly send it")
    slack.add_argument("cluster_id")
    slack.add_argument("--send", action="store_true", help="post to the channel bound to SLACK_WEBHOOK_URL")
    evidence = commands.add_parser("evidence", help="query a service's Humio and Beacon evidence window")
    evidence.add_argument("service")
    evidence.add_argument("--at", type=datetime.fromisoformat, help="ISO timestamp with timezone; default now")
    commands.add_parser("replay", help="evaluate the labelled demo in an isolated temporary database")
    serve = commands.add_parser("serve", help="start the read-only local dashboard and API")
    serve.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    rules, catalog = load_config()
    if args.command == "replay":
        print(json.dumps(replay(rules, catalog), indent=2))
        return
    store = Store(args.db, rules, catalog)
    if args.command == "serve":
        uvicorn.run(create_app(store), host="127.0.0.1", port=args.port)
    else:
        try:
            if args.command == "demo":
                print(json.dumps({"inserted": load_demo(store), "database": str(args.db)}))
            elif args.command == "sync":
                result, failed = asyncio.run(sync_all(store, webhook_path() if args.send_slack else None))
                print(json.dumps(result, indent=2))
                if failed:
                    parser.exit(1, "triageiq: sync incomplete; see collector and delivery results above\n")
            elif args.command == "notify-slack":
                print(json.dumps(notify(store, args.cluster_id, webhook_path() if args.send else None), indent=2))
            elif args.command == "evidence":
                if not catalog.get(args.service):
                    parser.error("service not in catalog")
                store.set_mode("jira")
                window = asyncio.run(collect_window(args.service, args.at or datetime.now(UTC), rules.lookback_minutes))
                store.save_evidence(window)
                print(json.dumps(window, indent=2))
                if has_failure(window):
                    parser.exit(1, "triageiq: evidence collection incomplete\n")
            else:
                print(json.dumps(asdict(asyncio.run(sync_jira(store)))))
        except (ValueError, SourceError, SlackError) as exc:
            parser.exit(1, f"triageiq: {exc}\n")
