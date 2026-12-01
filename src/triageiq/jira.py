import asyncio
from dataclasses import dataclass

from mcp import Client
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .events import JiraIssue, normalize, utc
from .mcp_client import SourceError, connect
from .store import Store


class JiraSyncError(SourceError):
    pass


class Page(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    total: int = Field(ge=0)
    issues: list[JiraIssue]


@dataclass
class SyncResult:
    read: int = 0
    inserted: int = 0
    watermark: str | None = None


async def import_pages(client: Client, store: Store, page_size: int = 50) -> SyncResult:
    saved = store.watermark()
    result = SyncResult(watermark=saved)
    cursor: tuple[str, str] | None = None
    while True:
        jql = "project IN (INC, SUP)"
        if cursor:
            stamp, key = cursor
            jql += f' AND (updated > "{stamp}" OR (updated = "{stamp}" AND key > "{key}"))'
        elif saved:
            jql += f' AND updated >= "{saved}"'
        reply = await client.call_tool("jira_search_issues", {
            "jql": jql + " ORDER BY updated ASC, key ASC", "max_results": page_size,
            "fields": ["summary", "description", "components", "labels", "priority", "issuetype", "status", "updated"],
        })
        if reply.is_error:
            raise JiraSyncError("jira_search_issues rejected the read request; check Jira permissions and JQL support")
        try:
            page = Page.model_validate(reply.structured_content)
        except ValidationError:
            raise JiraSyncError("jira_search_issues returned an invalid issue or page; watermark not advanced") from None
        if page.total and not page.issues:
            raise JiraSyncError("Jira returned an empty non-final page")
        for issue in page.issues:
            next_cursor = utc(issue.fields.updated), issue.key
            if cursor and next_cursor <= cursor:
                raise JiraSyncError("Jira pagination did not advance")
            cursor = next_cursor
            result.inserted += store.ingest(normalize(issue, store.catalog))
            result.read += 1
            result.watermark = cursor[0]
        if len(page.issues) >= page.total:
            return result


async def sync_jira(store: Store) -> SyncResult:
    store.set_mode("jira")
    completed = False
    try:
        async with asyncio.timeout(120), connect("jira") as client:
            result = await import_pages(client, store)
        store.sync_status("ok", result.watermark)
        completed = True
        return result
    except TimeoutError:
        raise JiraSyncError("Jira sync timed out; watermark not advanced") from None
    finally:
        if not completed:
            store.sync_status("failed")
