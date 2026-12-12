"""Drive a umcp fixture server with the official MCP Python SDK.

Usage:
  python_client.py stdio <revision> <connect-mode> <server-python> <sync|async>
  python_client.py http  <revision> <connect-mode> <url>

<connect-mode> is ``legacy`` (initialize handshake) or ``auto`` (the SDK
probes ``server/discover`` first and must fall back to ``initialize``).
Prints one JSON object with the observed results; exits non-zero on failure.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import anyio
import mcp.client.session as client_session
from mcp import types
from mcp.client.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp.shared.exceptions import MCPError

FIXTURE = Path(__file__).with_name("fixture_server.py")
AT_LEAST = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")


def at_least(version: str, minimum: str) -> bool:
    return AT_LEAST.index(version) >= AT_LEAST.index(minimum)


async def main() -> dict:
    transport, revision, connect_mode = sys.argv[1], sys.argv[2], sys.argv[3]
    # The SDK always proposes its newest handshake revision; pin the one under test.
    client_session.LATEST_HANDSHAKE_VERSION = revision
    if transport == "stdio":
        target = StdioServerParameters(command=sys.argv[4], args=[str(FIXTURE), sys.argv[5]])
    else:
        target = sys.argv[4]

    notifications = {"count": 0}

    async def on_message(message) -> None:
        method = getattr(getattr(message, "root", message), "method", None)
        if method == "notifications/tools/list_changed":
            notifications["count"] += 1

    async def wait_for_notification(after: int) -> bool:
        with anyio.move_on_after(5):
            while notifications["count"] <= after:
                await anyio.sleep(0.025)
        return notifications["count"] > after

    elicited: list[dict] = []

    async def on_elicit(context, params) -> types.ElicitResult:
        elicited.append({"message": params.message, "mode": getattr(params, "mode", None)})
        return types.ElicitResult(action="accept", content={"name": "Ada", "ok": True})

    failures: list[str] = []
    observed: dict = {}

    def check(condition: bool, label: str) -> None:
        if not condition:
            failures.append(label)

    async with Client(target, mode=connect_mode, message_handler=on_message, elicitation_callback=on_elicit, cache=None) as client:
        observed["protocolVersion"] = client.session.protocol_version
        check(client.session.protocol_version == revision, "negotiated revision")

        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        check({"add", "fail", "announce", "linked"} <= set(tools), "tools/list")
        check(tools["linked"].title == "Linked report", "tool title")
        observed["linkedIcons"] = [icon.src for icon in (tools["linked"].icons or [])]

        added = await client.call_tool("add", {"a": 2, "b": 3})
        observed["add"] = {"text": added.content[0].text, "structured": added.structured_content}
        check(added.content[0].text == "5" and not added.is_error, "tools/call result")

        for name, arguments in (("add", {"a": 1}), ("fail", {})):
            try:
                result = await client.call_tool(name, arguments)
            except MCPError as error:
                observed[f"{name}-error"] = {"code": error.code}
                check(not at_least(revision, "2025-11-25") and error.code == -32602, f"{name} failure before 2025-11-25")
            else:
                observed[f"{name}-error"] = {"isError": result.is_error, "text": result.content[0].text}
                check(at_least(revision, "2025-11-25") and result.is_error, f"{name} failure as isError")

        try:
            await client.call_tool("missing", {})
            check(False, "unknown tool raises")
        except MCPError as error:
            observed["unknown-tool"] = error.code
            check(error.code == -32602, "unknown tool code")

        linked = await client.call_tool("linked", {})
        observed["linked"] = [item.type for item in linked.content]
        expected_type = "resource_link" if at_least(revision, "2025-06-18") else "text"
        check(linked.content[1].type == expected_type, "resource link by revision")

        prompt = await client.get_prompt("greet", {"name": "Ada"})
        check("Hello, Ada" in prompt.messages[0].content.text, "prompts/get")
        resources = (await client.list_resources()).resources
        report = next(resource for resource in resources if resource.name == "report")
        contents = (await client.read_resource(report.uri)).contents
        check(contents[0].text == "all good", "resources/read")
        await client.send_ping()

        if transport == "http":
            await anyio.sleep(0.3)  # the GET stream opens asynchronously after initialize
        check((await client.call_tool("announce", {})).content[0].text == "sent", "announce")
        observed["notified"] = await wait_for_notification(0)
        check(observed["notified"], "server notification delivered")

        confirmed = (await client.call_tool("confirm", {})).content[0].text
        observed["elicitation"] = {"result": confirmed, "requests": elicited}
        if at_least(revision, "2025-06-18"):
            check(json.loads(confirmed) == {"action": "accept", "content": {"name": "Ada", "ok": True}}, "form elicitation round trip")
            check(len(elicited) == 1 and elicited[0]["message"] == "Please confirm", "elicitation request")
        else:
            check(confirmed == "unsupported" and not elicited, "no elicitation before 2025-06-18")

        if transport == "http":
            # The server closes the GET stream and notifies while it is down; the
            # SDK reconnects with Last-Event-ID and must receive it by replay.
            before = notifications["count"]
            dropped = await client.call_tool("drop_stream", {})
            check(dropped.content[0].text == "dropped", "drop_stream")
            observed["resumed"] = await wait_for_notification(before)
            check(observed["resumed"], "missed event replayed after reconnection")

    observed["failures"] = failures
    return observed


if __name__ == "__main__":
    result = anyio.run(main)
    print(json.dumps(result))
    sys.exit(1 if result["failures"] else 0)
