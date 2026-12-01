from datetime import datetime

from mcp import types
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ResourceNotFoundError, ToolError
from pydantic import JsonValue

from .monitor import Monitor
from .rules import Severity
from .store import Status


def build_server(monitor: Monitor) -> MCPServer:
    server = MCPServer("beacon-alert", instructions="Read local ShopSphere readiness, rules and alert episodes.")
    read = types.ToolAnnotations(readOnlyHint=True, openWorldHint=False)

    @server.tool(annotations=read, structured_output=True)
    @server.resource("beacon://alert/{alert_id}", mime_type="application/json")
    def beacon_get_alert(alert_id: str) -> dict[str, JsonValue]:
        """Read an episode with its ordered state transitions."""
        try:
            return monitor.store.detail(alert_id)
        except LookupError as exc:
            raise ResourceNotFoundError(str(exc)) from exc

    @server.tool(annotations=read, structured_output=True)
    def beacon_get_health_status(service: str | None = None) -> dict[str, JsonValue]:
        """Read the latest readiness and scrape results per physical instance."""
        return monitor.health(service)

    @server.tool(annotations=read, structured_output=True)
    @server.resource("beacon://rule/{rule_id}", mime_type="application/json")
    def beacon_get_rule(rule_id: str) -> dict[str, JsonValue]:
        """Read the validated rule definition and version."""
        try:
            return monitor.pack.get(rule_id)
        except LookupError as exc:
            raise ResourceNotFoundError(str(exc)) from exc

    @server.tool(annotations=read, structured_output=True)
    def beacon_list_alerts(status: Status | None = None, service: str | None = None, severity: Severity | None = None,
                          rule_id: str | None = None, since: datetime | None = None, until: datetime | None = None,
                          limit: int = 100, cursor: str | None = None) -> dict[str, JsonValue]:
        """List episodes newest first. Time filters apply to the start of the episode."""
        try:
            return monitor.store.alerts(status, service, severity, rule_id, since, until, limit, cursor)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool(annotations=read, structured_output=True)
    def beacon_list_rules(service: str | None = None) -> dict[str, JsonValue]:
        """List rules, including wildcard rules that apply to the requested service."""
        return monitor.pack.listing(service)

    @server.resource("beacon://rules", mime_type="application/json")
    def all_rules() -> dict:
        return monitor.pack.listing()

    return server
