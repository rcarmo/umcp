"""Behaviour that depends on the negotiated MCP revision.

Covers 2024-11-05, 2025-03-26, 2025-06-18 and 2025-11-25 in the sync and
async servers: negotiation, the HTTP version-header fallback, tool errors as
``isError`` results (2025-11-25), explicit tool results and resource links
(2025-06-18), and ``title``/``icons`` metadata.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from aioumcp import AsyncMCPServer
from umcp import MCPServer
from umcp_shared import (
    SUPPORTED_PROTOCOL_VERSIONS,
    MCPRequestContext,
    MCPToolResult,
    is_recommended_tool_name,
    protocol_version_at_least,
    resource_link,
    text_content,
)

ROOT = Path(__file__).resolve().parent.parent
REVISIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")


class SyncTools(MCPServer):
    def tool_add(self, a: int, b: int) -> int:
        """Add two integers."""
        return a + b

    def tool_explode(self) -> str:
        """Fail with an internal error."""
        raise RuntimeError("secret internal detail")

    def tool_reject(self, value: str) -> str:
        """Reject every value."""
        raise ValueError(f"value {value!r} is not allowed")

    def tool_linked(self) -> MCPToolResult:
        """Return a resource link."""
        return MCPToolResult(content=[
            text_content("see the report"),
            resource_link("file:///report.txt", "report", title="Report", mime_type="text/plain"),
        ])


class AsyncTools(AsyncMCPServer):
    async def tool_add(self, a: int, b: int) -> int:
        """Add two integers."""
        return a + b

    async def tool_explode(self) -> str:
        """Fail with an internal error."""
        raise RuntimeError("secret internal detail")

    async def tool_reject(self, value: str) -> str:
        """Reject every value."""
        raise ValueError(f"value {value!r} is not allowed")

    async def tool_linked(self) -> MCPToolResult:
        """Return a resource link."""
        return MCPToolResult(content=[
            text_content("see the report"),
            resource_link("file:///report.txt", "report", title="Report", mime_type="text/plain"),
        ])


def _call(server, method: str, params: dict, version: str | None, transport: str = "stdio") -> dict:
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    context = MCPRequestContext(transport=transport, protocol_version=version)
    if isinstance(server, AsyncMCPServer):
        return asyncio.run(server.process_request_async(payload, context=context))
    return server.process_request(payload, context=context)


SERVERS = [SyncTools, AsyncTools]


def test_supported_versions_are_newest_first():
    assert SUPPORTED_PROTOCOL_VERSIONS == ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
    assert protocol_version_at_least("2025-11-25", "2025-06-18")
    assert not protocol_version_at_least("2025-03-26", "2025-06-18")
    assert not protocol_version_at_least(None, "2024-11-05")
    assert not protocol_version_at_least("2099-01-01", "2024-11-05")


@pytest.mark.parametrize("server_cls", SERVERS)
@pytest.mark.parametrize("version", REVISIONS)
def test_initialize_negotiates_every_revision(server_cls, version):
    response = _call(server_cls(), "initialize", {"protocolVersion": version, "capabilities": {}}, None)
    assert response["result"]["protocolVersion"] == version


@pytest.mark.parametrize("server_cls", SERVERS)
def test_unknown_version_falls_back_to_newest(server_cls):
    response = _call(server_cls(), "initialize", {"protocolVersion": "2099-01-01", "capabilities": {}}, None)
    assert response["result"]["protocolVersion"] == "2025-11-25"


@pytest.mark.parametrize("server_cls", SERVERS)
def test_tool_failures_are_tool_results_from_2025_11_25(server_cls):
    server = server_cls()
    cases = [
        ({"name": "add", "arguments": {"a": 1}}, -32602, "Required parameter 'b' is missing"),
        ({"name": "add", "arguments": {"a": 1, "b": 2, "c": 3}}, -32602, "Unrecognized parameter(s): c"),
        ({"name": "reject", "arguments": {"value": "x"}}, -32602, "value 'x' is not allowed"),
        ({"name": "explode", "arguments": {}}, -32603, "Tool execution failed"),
    ]
    for params, code, message in cases:
        # Network transports hide internal failure details.
        modern = _call(server, "tools/call", params, "2025-11-25", transport="streamable-http")
        assert modern["result"]["isError"] is True, params
        assert modern["result"]["content"] == [{"type": "text", "text": message}]
        assert "secret internal detail" not in json.dumps(modern)
        for older in ("2025-06-18", "2025-03-26", None):
            legacy = _call(server, "tools/call", params, older, transport="streamable-http")
            assert legacy["error"]["code"] == code, (params, older)
            assert legacy["error"]["message"] == message

    # Protocol errors stay protocol errors in every revision.
    for version in REVISIONS:
        unknown = _call(server, "tools/call", {"name": "missing"}, version)
        assert unknown["error"] == {"code": -32602, "message": "Unknown tool: missing"}
        prompt = _call(server, "prompts/get", {"name": "missing"}, version)
        assert prompt["error"]["code"] == -32602


@pytest.mark.parametrize("server_cls", SERVERS)
def test_resource_links_are_downgraded_for_older_revisions(server_cls):
    server = server_cls()
    modern = _call(server, "tools/call", {"name": "linked"}, "2025-06-18")["result"]
    assert modern["content"][1] == {
        "type": "resource_link", "uri": "file:///report.txt", "name": "report",
        "title": "Report", "mimeType": "text/plain",
    }
    assert "isError" not in modern and "structuredContent" not in modern
    legacy = _call(server, "tools/call", {"name": "linked"}, "2025-03-26")["result"]
    assert legacy["content"][1] == {"type": "text", "text": "Report: file:///report.txt"}


@pytest.mark.parametrize("server_cls", SERVERS)
def test_explicit_results_respect_output_schema(server_cls):
    server = server_cls()
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"], "additionalProperties": False}
    server.register_tool("good", lambda: MCPToolResult(content=[text_content("1")], structured_content={"n": 1}), output_schema=schema)
    server.register_tool("missing", lambda: MCPToolResult(content=[text_content("1")]), output_schema=schema)
    server.register_tool("failed", lambda: MCPToolResult(content=[text_content("no")], is_error=True), output_schema=schema)
    server.register_tool("bad_item", lambda: MCPToolResult(content=["text"]))

    good = _call(server, "tools/call", {"name": "good"}, "2025-11-25")["result"]
    assert good == {"content": [{"type": "text", "text": "1"}], "structuredContent": {"n": 1}}
    failed = _call(server, "tools/call", {"name": "failed"}, "2025-11-25")["result"]
    assert failed["isError"] is True and "structuredContent" not in failed
    for name in ("missing", "bad_item"):
        response = _call(server, "tools/call", {"name": name}, "2025-11-25")
        assert response["error"]["code"] == -32603, name


def _send(server, message: dict):
    payload = json.dumps({"jsonrpc": "2.0", **message})
    if isinstance(server, AsyncMCPServer):
        return asyncio.run(server.process_request_async(payload))
    return server.process_request(payload)


@pytest.mark.parametrize("server_cls", SERVERS)
def test_ping_and_unknown_notifications(server_cls):
    server = server_cls()
    assert _send(server, {"id": 7, "method": "ping"}) == {"jsonrpc": "2.0", "id": 7, "result": {}}
    # Notifications never get a response, known or not.
    assert _send(server, {"method": "ping"}) is None
    assert _send(server, {"method": "notifications/roots/list_changed"}) is None
    assert _send(server, {"id": 8, "method": "no/such/method"})["error"]["code"] == -32601


@pytest.mark.parametrize("server_cls", SERVERS)
def test_non_object_output_schemas_are_wrapped(server_cls):
    server = server_cls()
    server.register_tool("count", lambda: 3, output_schema={"type": "integer"})
    server.register_tool("names", lambda: ["a", "b"], output_schema={"type": "array", "items": {"type": "string"}})
    server.register_tool("greeting", lambda: "hi", output_schema={"type": "string"})
    server.register_tool("record", lambda: {"n": 1}, output_schema={"type": "object", "properties": {"n": {"type": "integer"}}})
    tools = {tool["name"]: tool for tool in _call(server, "tools/list", {}, "2025-11-25")["result"]["tools"]}
    for name in ("count", "names"):
        assert tools[name]["outputSchema"]["type"] == "object", name
        assert tools[name]["outputSchema"]["required"] == ["result"], name
    assert "outputSchema" not in tools["greeting"]
    assert tools["record"]["outputSchema"]["type"] == "object"
    assert "result" not in tools["record"]["outputSchema"].get("properties", {})

    count = _call(server, "tools/call", {"name": "count"}, "2025-11-25")["result"]
    assert count == {"content": [{"type": "text", "text": "3"}], "structuredContent": {"result": 3}}
    names = _call(server, "tools/call", {"name": "names"}, "2025-11-25")["result"]
    assert names["structuredContent"] == {"result": ["a", "b"]} and json.loads(names["content"][0]["text"]) == ["a", "b"]
    greeting = _call(server, "tools/call", {"name": "greeting"}, "2025-11-25")["result"]
    assert greeting == {"content": [{"type": "text", "text": "hi"}]}
    assert _call(server, "tools/call", {"name": "record"}, "2025-11-25")["result"]["structuredContent"] == {"n": 1}


@pytest.mark.parametrize("server_cls", SERVERS)
def test_inferred_scalar_return_types_get_object_output_schemas(server_cls):
    tools = {tool["name"]: tool for tool in _call(server_cls(), "tools/list", {}, "2025-11-25")["result"]["tools"]}
    # The internal wrapping marker is never advertised.
    assert tools["add"]["outputSchema"] == {"type": "object", "properties": {"result": {"type": "integer"}}, "required": ["result"]}
    assert "outputSchema" not in tools["explode"]  # -> str stays text-only


@pytest.mark.parametrize("server_cls", SERVERS)
def test_discovery_reads_only_conventionally_named_members(server_cls):
    reads: list[str] = []

    class WithProperties(server_cls):
        @property
        def database(self):
            reads.append("database")
            raise RuntimeError("not connected")

        @property
        def tool_like_property(self):
            reads.append("tool_like_property")
            return "not a method"

        def prompt_hello(self) -> str:
            """Say hello."""
            return "hello"

    server = WithProperties()
    tools = _call(server, "tools/list", {}, "2025-11-25")["result"]["tools"]
    assert [tool["name"] for tool in tools] == sorted(tool["name"] for tool in tools)
    assert "like_property" not in {tool["name"] for tool in tools}
    assert [p["name"] for p in _call(server, "prompts/list", {}, "2025-11-25")["result"]["prompts"]] == ["hello"]
    assert "database" not in reads  # unrelated properties are never evaluated


@pytest.mark.parametrize("server_cls", SERVERS)
def test_server_info_implementation_fields(server_cls):
    plain = _call(server_cls(), "initialize", {"protocolVersion": "2025-11-25", "capabilities": {}}, None)["result"]
    assert plain["serverInfo"] == {"name": server_cls.__name__, "version": "0.4.0"}

    class Described(server_cls):
        server_name = "reports"
        server_version = "1.2.3"
        server_title = "Report server"
        server_description = "Serves reports."
        server_website_url = "https://example.test/"
        server_icons = [{"src": "https://example.test/icon.png", "sizes": ["48x48"]}]

    info = _call(Described(), "initialize", {"protocolVersion": "2025-11-25", "capabilities": {}}, None)["result"]["serverInfo"]
    assert info == {
        "name": "reports",
        "version": "1.2.3",
        "title": "Report server",
        "description": "Serves reports.",
        "websiteUrl": "https://example.test/",
        "icons": [{"src": "https://example.test/icon.png", "sizes": ["48x48"]}],
    }


def test_result_helpers_are_exported():
    import aioumcp
    import umcp

    for module in (umcp, aioumcp):
        assert module.MCPToolResult is MCPToolResult
        assert module.text_content is text_content
        assert module.resource_link is resource_link


@pytest.mark.parametrize("server_cls", SERVERS)
def test_title_icons_and_tool_name_guidance(server_cls, caplog):
    server = server_cls()
    icons = [{"src": "https://example.test/icon.png", "mimeType": "image/png", "sizes": ["48x48"]}]
    server.register_tool("weather.lookup", lambda city: city, title="Weather", icons=icons)
    server.register_prompt("summary", lambda text: text, title="Summary", icons=icons)
    server.register_resource("file:///notes", lambda: "notes", icons=icons)
    with caplog.at_level(logging.WARNING, logger=server.logger.name):
        server.register_tool("bad name", lambda: "x")
    assert "does not follow MCP naming guidance" in caplog.text
    with pytest.raises(ValueError, match="icons"):
        server.register_tool("x", lambda: "x", icons=[{"mimeType": "image/png"}])

    tools = {tool["name"]: tool for tool in _call(server, "tools/list", {}, "2025-11-25")["result"]["tools"]}
    assert tools["weather.lookup"]["title"] == "Weather"
    assert tools["weather.lookup"]["icons"] == icons
    prompts = {prompt["name"]: prompt for prompt in _call(server, "prompts/list", {}, "2025-11-25")["result"]["prompts"]}
    assert prompts["summary"]["title"] == "Summary" and prompts["summary"]["icons"] == icons
    resources = _call(server, "resources/list", {}, "2025-11-25")["result"]["resources"]
    assert resources[0]["icons"] == icons

    assert is_recommended_tool_name("a.b-c_D9")
    assert not is_recommended_tool_name("")
    assert not is_recommended_tool_name("x" * 129)
    assert not is_recommended_tool_name("with/slash")


STDIO_SCRIPT = """
import sys
sys.path[:0] = [{root!r}, {tests!r}]
from test_protocol_revisions import SyncTools, AsyncTools
import asyncio
server = SyncTools() if sys.argv[1] == "sync" else AsyncTools()
if sys.argv[1] == "sync":
    server.run([])
else:
    asyncio.run(server.run_async([]))
"""


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_stdio_tracks_the_negotiated_version(tmp_path, mode):
    script = tmp_path / "server.py"
    script.write_text(STDIO_SCRIPT.format(root=str(ROOT), tests=str(ROOT / "tests")))
    messages = [
        {"jsonrpc": "2.0", "id": 0, "method": "tools/call", "params": {"name": "add", "arguments": {"a": 1}}},
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "add", "arguments": {"a": 1}}},
    ]
    stdin = "".join(json.dumps(message) + "\n" for message in messages)
    completed = subprocess.run(
        [sys.executable, str(script), mode], input=stdin, capture_output=True, text=True, timeout=20, cwd=tmp_path,
    )
    responses = {item["id"]: item for item in map(json.loads, completed.stdout.splitlines())}
    # Before initialize the version is unknown, so the oldest behaviour applies.
    assert responses[0]["error"]["code"] == -32602
    assert responses[1]["result"]["protocolVersion"] == "2025-11-25"
    assert responses[2]["result"]["isError"] is True


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


HTTP_SCRIPT = """
import sys, asyncio
sys.path[:0] = [{root!r}, {tests!r}]
from test_protocol_revisions import SyncTools, AsyncTools
if sys.argv[1] == "sync":
    SyncTools().run(sys.argv[2:])
else:
    asyncio.run(AsyncTools().run_async(sys.argv[2:]))
"""


def _post(port: int, body: dict, headers: dict[str, str] | None = None) -> tuple[http.client.HTTPResponse, dict | None]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request("POST", "/mcp", body=json.dumps(body), headers={
        "Content-Type": "application/json", "Accept": "application/json", **(headers or {}),
    })
    response = connection.getresponse()
    raw = response.read()
    connection.close()
    return response, json.loads(raw) if raw else None


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_http_version_header_falls_back_to_session_version(tmp_path, mode):
    script = tmp_path / "server.py"
    script.write_text(HTTP_SCRIPT.format(root=str(ROOT), tests=str(ROOT / "tests")))
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, str(script), mode, "--http", "--port", str(port)],
        cwd=tmp_path, env=dict(os.environ, PYTHONPATH=str(ROOT)),
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    bad_call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "add", "arguments": {"a": 1}}}
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                response, payload = _post(port, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                                 "params": {"protocolVersion": "2025-11-25", "capabilities": {}}})
                break
            except OSError:
                if process.poll() is not None or time.monotonic() > deadline:
                    raise AssertionError(process.stderr.read() if process.stderr else "no server") from None
                time.sleep(0.05)
        session = response.getheader("Mcp-Session-Id")
        assert payload["result"]["protocolVersion"] == "2025-11-25" and session

        # Header omitted: the session's negotiated version applies.
        response, payload = _post(port, bad_call, {"Mcp-Session-Id": session})
        assert response.status == 200 and payload["result"]["isError"] is True
        # Header present but different from the session: rejected.
        response, payload = _post(port, bad_call, {"Mcp-Session-Id": session, "MCP-Protocol-Version": "2025-06-18"})
        assert response.status == 400 and payload["received"] == "2025-06-18"
        # No header and no session: assume 2025-03-26, so a JSON-RPC error.
        response, payload = _post(port, bad_call)
        assert response.status == 200 and payload["error"]["code"] == -32602
        response, payload = _post(port, bad_call, {"MCP-Protocol-Version": "2025-11-25"})
        assert payload["result"]["isError"] is True
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
