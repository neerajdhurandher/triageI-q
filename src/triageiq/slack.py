import http.client
import json
import os
import re
import time
from contextlib import closing
from html import escape

from .events import redact
from .store import Store


class SlackError(RuntimeError):
    pass


class DeliveryUnconfirmed(SlackError):
    pass


def webhook_path() -> str:
    value = os.getenv("SLACK_WEBHOOK_URL", "")
    if not value:
        raise SlackError("set SLACK_WEBHOOK_URL in your local environment before enabling delivery")
    match = re.fullmatch(r"https://hooks\.slack\.com(/services/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)", value)
    if not match:
        raise SlackError("SLACK_WEBHOOK_URL must be an HTTPS incoming webhook on hooks.slack.com")
    return match[1]


def safe(value: str, limit: int) -> str:
    return escape(" ".join(redact(value).split()), quote=False)[:limit]


def message(detail: dict, demo: bool) -> dict:
    report = detail["rca"]
    prefix = "DEMO - not a production alert | " if demo else ""
    heading = f"{prefix}TriageIQ {detail['class']}: {safe(detail['service'], 65)}"
    keys = list(dict.fromkeys(m["key"] for m in detail["members"]))
    issues = ", ".join(keys[:8]) + (f" (+{len(keys)-8} more)" if len(keys) > 8 else "")
    incident = (f"{safe(detail['title'], 350)}\nJira: {issues}\nOwner: {safe(detail['owner'], 80)} | "
                f"Onset: {detail['first_seen']} | Score: {detail['score']:.1f}/100")
    rca = [f"RCA ({report['status']}) - hypotheses, not confirmed causes:"]
    for h in report["hypotheses"][:3]:
        refs = ", ".join(safe(e["ref"], 64) for e in h["evidence"][:3])
        rca.append(f"{h['rank']}. {safe(h['title'], 180)} ({h['confidence']} confidence; evidence: {refs})")
    if not report["hypotheses"]:
        rca.append("No supported root-cause hypothesis yet.")
    if window := report.get("live_evidence"):
        for key in ("humio", "beacon"):
            result = window[key]
            rca.append(f"{key.title()}: {result['status']} | observations: {len(result['items'])}")
    if report["suggested_actions"]:
        rca.append("Suggested check: " + safe(report["suggested_actions"][0], 240))
    sections = [incident, "\n".join(rca), f"Cluster: {detail['id']}"]
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": heading}}]
    blocks.extend({"type": "section", "text": {"type": "plain_text", "text": s}} for s in sections)
    return {"text": "\n".join([heading, *sections]), "mrkdwn": False, "blocks": blocks,
            "unfurl_links": False, "unfurl_media": False}


def post(path: str, payload: dict) -> None:
    body = json.dumps(payload).encode()
    for attempt in range(4):
        with closing(http.client.HTTPSConnection("hooks.slack.com", timeout=5)) as conn:
            try:
                conn.connect()
            except OSError:
                raise SlackError("could not connect to Slack; check network and TLS configuration") from None
            try:
                conn.request("POST", path, body=body, headers={"Content-Type": "application/json"})
                response = conn.getresponse()
                status = response.status
                if status == 200 and response.read(64).strip() == b"ok":
                    return
                retry_after = response.getheader("Retry-After")
            except (OSError, http.client.HTTPException):
                raise DeliveryUnconfirmed("Slack acknowledgement was lost; check the channel before retrying") from None
        if 200 <= status < 300:
            raise DeliveryUnconfirmed("Slack did not acknowledge with 'ok'; check the channel")
        if attempt == 3 or (status != 429 and not 500 <= status < 600):
            raise SlackError(f"Slack rejected delivery (HTTP {status}); verify the webhook and channel")
        delay = 2 ** attempt
        if retry_after is not None:
            if not re.fullmatch(r"\d{1,8}", retry_after) or int(retry_after) > 30:
                raise SlackError(f"Slack requested a longer retry interval (HTTP {status}); retry later")
            delay = max(delay, int(retry_after))
        time.sleep(delay)


def notify(store: Store, cid: str, path: str | None) -> dict:
    detail = store.detail(cid)
    if not detail:
        raise ValueError(f"cluster not found: {cid}")
    if detail["class"] not in ("Critical", "Blocker") or detail["state"] != "open" or not detail["rca"]:
        raise ValueError("only open Critical/Blocker clusters with an RCA can be sent")
    payload = message(detail, store.health()["mode"] == "demo")
    if path is None:
        return {"cluster_id": cid, "status": "preview", "message": payload["text"]}
    if not store.claim_slack(cid):
        return {"cluster_id": cid, "status": "already_sent"}
    try:
        post(path, payload)
    except DeliveryUnconfirmed:
        store.finish_slack(cid, "unconfirmed")
        raise
    except SlackError:
        store.finish_slack(cid, "failed")
        raise
    store.finish_slack(cid, "sent")
    return {"cluster_id": cid, "status": "sent"}
