from datetime import datetime
from functools import wraps
from typing import Literal

from mcp import types
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ResourceNotFoundError
from pydantic import BaseModel, JsonValue

from .config import Settings
from .domain import (
    FIELDS, PROJECTS, Body, Expand, Issue, IssueInput, JiraError, LinkType, Name, Names, Page, Summary,
)
from .store.repository import Store


def build_server(store: Store, settings: Settings) -> MCPServer:
    server = MCPServer("jira-local", instructions="Local synthetic ShopSphere tickets. Use JQL to search.")
    read = types.ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    append = types.ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    transition = types.ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False,
                                       openWorldHint=False)

    def tool(annotations):
        def register(fn):
            @wraps(fn)
            def invoke(*args, **kwargs):
                try:
                    result = fn(*args, **kwargs)
                except JiraError as exc:
                    return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=str(exc))])
                data = result.model_dump(mode="json", exclude_none=True) if isinstance(result, BaseModel) else result
                if isinstance(result, Page):
                    summary = f"Returned {len(result.issues)} of {result.total} matching issues."
                elif isinstance(result, Issue):
                    summary = f"{result.key}: {result.fields.get('summary', '')}"
                else:
                    summary = next((f"{len(items)} {key}." for key, items in data.items() if isinstance(items, list)),
                                   f"Completed {fn.__name__}.")
                return types.CallToolResult(structuredContent=data, content=[types.TextContent(type="text", text=summary)])

            return server.tool(annotations=annotations, structured_output=True)(invoke)
        return register

    def require_writes() -> None:
        if not settings.allow_writes:
            raise JiraError("WRITES_DISABLED", "set JIRA_MCP_ALLOW_WRITES=true to enable MCP writes")

    @tool(append)
    def jira_add_comment(key: str, body: Body, idempotency_key: Name) -> dict[str, JsonValue]:
        """Append a plain-text comment once for the supplied idempotency key."""
        require_writes()
        return store.add_comment(key, body, "mcp-bot", idempotency_key)

    @tool(append)
    def jira_add_labels(key: str, labels: Names) -> Issue:
        """Add labels without removing existing ones."""
        require_writes()
        return store.add_labels(key, labels, "mcp-bot")

    @tool(append)
    def jira_create_issue(project: Name, issue_type: Name, summary: Summary, idempotency_key: Name,
                          description: str = "", priority: Name = "Major", components: Names | None = None,
                          labels: Names | None = None, custom_fields: dict[str, JsonValue] | None = None) -> Issue:
        """Create a synthetic issue, or return the original result on retry."""
        require_writes()
        data = IssueInput(project=project, issue_type=issue_type, summary=summary, description=description,
                          priority=priority, components=components or [], labels=labels or [],
                          custom_fields=custom_fields or {})
        return store.create(data, "mcp-bot", idempotency_key)

    @tool(read)
    def jira_get_changelog(key: str, since: datetime | None = None) -> dict[str, JsonValue]:
        """Read an issue's field history in chronological order."""
        return store.get_history(key, since)

    @tool(read)
    def jira_get_comments(key: str, since: datetime | None = None) -> dict[str, JsonValue]:
        """Read plain-text comments, optionally since a UTC timestamp."""
        return store.get_comments(key, since)

    @tool(read)
    @server.resource("jira://fields", mime_type="application/json")
    def jira_get_fields() -> dict[str, JsonValue]:
        """Describe the seven demo custom fields and their allowed values."""
        return {"fields": [f.model_dump() for f in FIELDS]}

    @tool(read)
    def jira_get_issue(key: str, expand: list[Expand] | None = None) -> Issue:
        """Read an issue with comments and links; request changelog for its history."""
        return store.get(key, history="changelog" in (expand or []))

    @server.resource("jira://issue/{key}", mime_type="application/json")
    def issue_resource(key: str) -> str:
        try:
            return store.get(key, history=True).model_dump_json()
        except JiraError as exc:
            raise ResourceNotFoundError(str(exc)) from exc

    @tool(read)
    def jira_get_linked_issues(key: str, link_types: list[LinkType] | None = None) -> dict[str, JsonValue]:
        """List inward and outward links from an issue."""
        return store.get_links(key, link_types)

    @tool(append)
    def jira_link_issues(from_key: str, to_key: str, link_type: LinkType) -> dict[str, JsonValue]:
        """Create a typed, directed link between two issues."""
        require_writes()
        return store.link(from_key, to_key, link_type, "mcp-bot")

    @tool(read)
    @server.resource("jira://projects", mime_type="application/json")
    def jira_list_projects() -> dict[str, JsonValue]:
        """List projects available in this local Jira."""
        return {"projects": [{"key": k, "name": name, "issueTypes": list(issue_types)}
                             for k, (name, issue_types) in PROJECTS.items()]}

    @tool(read)
    def jira_search_issues(jql: str, start_at: int = 0, max_results: int = 50,
                           fields: list[str] | None = None, expand: list[Literal["changelog"]] | None = None) -> Page:
        """Search issues with the local JQL subset; return a page and total match count."""
        return store.search(jql, start_at, max_results, fields, bool(expand))

    @tool(transition)
    def jira_transition_issue(key: str, to_status: str, resolution: str | None = None,
                              comment: Body | None = None) -> Issue:
        """Move an issue to a valid next status; resolving requires a resolution."""
        require_writes()
        return store.transition(key, to_status, resolution, comment, "mcp-bot")

    return server
