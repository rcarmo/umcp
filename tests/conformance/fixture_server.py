"""Fixture server for the independent-client (official SDK) conformance runs.

Usage: fixture_server.py sync|async [umcp server arguments...]
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from aioumcp import AsyncMCPServer  # noqa: E402
from umcp import MCPServer  # noqa: E402
from umcp_shared import MCPToolResult, get_request_context, resource_link, text_content  # noqa: E402

ICON = {"src": "https://example.test/icon.png", "mimeType": "image/png"}
CONFIRM_SCHEMA = {
    "type": "object",
    "properties": {"name": {"type": "string", "title": "Name"}, "ok": {"type": "boolean"}},
    "required": ["ok"],
}


def _outcome(result) -> str:
    return json.dumps({"action": result.action, "content": result.content})


def _linked() -> MCPToolResult:
    return MCPToolResult(content=[
        text_content("see the report"),
        resource_link("umcp://Fixture/report", "report", title="Report", mime_type="text/plain"),
    ])


def _register(server) -> None:
    server.register_tool("linked", _linked, description="Return a resource link.", title="Linked report", icons=[ICON])
    # Clients reconnect quickly, so the resumption check does not wait long.
    server.streamable_http_retry_ms = 100


def _drop_own_stream(server) -> bool:
    """Close the caller's Streamable HTTP GET stream, as a server restart or proxy timeout would."""
    session = server._streamable_http_sessions.get(get_request_context().session_id or "")
    if session is None:
        return False
    server._disconnect_streamable_http_session(session)
    return True


class SyncFixture(MCPServer):
    def __init__(self) -> None:
        super().__init__()
        _register(self)

    def tool_add(self, a: int, b: int) -> int:
        """Add two integers."""
        return a + b

    def tool_fail(self) -> str:
        """Always fail."""
        raise ValueError("fail was asked to fail")

    def tool_announce(self) -> str:
        """Send a tools/list_changed notification to every session."""
        self.notify_tool_list_changed()
        return "sent"

    def tool_drop_stream(self) -> str:
        """Close this session's event stream, then notify while it is down."""
        if not _drop_own_stream(self):
            return "no stream"
        self.notify_tool_list_changed()
        return "dropped"

    def tool_log(self) -> str:
        """Emit one log message for this request."""
        self.notify_log_message("info", "fixture log")
        return "logged"

    def tool_confirm(self) -> str:
        """Ask the user to confirm through form elicitation."""
        if not self.can_elicit():
            return "unsupported"
        return _outcome(self.elicit("Please confirm", CONFIRM_SCHEMA))

    def prompt_greet(self, name: str) -> str:
        """Greet someone."""
        return f"Hello, {name}"

    def resource_report(self) -> str:
        """A short report."""
        return "all good"


class AsyncFixture(AsyncMCPServer):
    def __init__(self) -> None:
        super().__init__()
        _register(self)

    async def tool_add(self, a: int, b: int) -> int:
        """Add two integers."""
        return a + b

    async def tool_fail(self) -> str:
        """Always fail."""
        raise ValueError("fail was asked to fail")

    async def tool_announce(self) -> str:
        """Send a tools/list_changed notification to every session."""
        await self.notify_tool_list_changed()
        return "sent"

    async def tool_drop_stream(self) -> str:
        """Close this session's event stream, then notify while it is down."""
        if not _drop_own_stream(self):
            return "no stream"
        await self.notify_tool_list_changed()
        return "dropped"

    async def tool_log(self) -> str:
        """Emit one log message for this request."""
        await self.notify_log_message("info", "fixture log")
        return "logged"

    async def tool_confirm(self) -> str:
        """Ask the user to confirm through form elicitation."""
        if not self.can_elicit():
            return "unsupported"
        return _outcome(await self.elicit("Please confirm", CONFIRM_SCHEMA))

    async def prompt_greet(self, name: str) -> str:
        """Greet someone."""
        return f"Hello, {name}"

    async def resource_report(self) -> str:
        """A short report."""
        return "all good"


if __name__ == "__main__":
    mode, args = sys.argv[1], sys.argv[2:]
    if mode == "sync":
        SyncFixture().run(args)
    else:
        asyncio.run(AsyncFixture().run_async(args))
