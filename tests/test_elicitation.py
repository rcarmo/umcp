"""Form-mode elicitation (server -> client requests) in the sync and async servers."""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

from umcp_shared import (
    ElicitationError,
    client_supports_form_elicitation,
    elicitation_request,
    parse_elicitation_response,
    validate_elicitation_schema,
)

ROOT = Path(__file__).resolve().parent.parent

SCHEMA = {
    "type": "object",
    "properties": {
        "confirm": {"type": "boolean", "title": "Confirm"},
        "seat": {"type": "string", "enum": ["aisle", "window"]},
        "count": {"type": "integer", "minimum": 1, "maximum": 4},
        "extras": {"type": "array", "items": {"anyOf": [{"const": "meal", "title": "Meal"}, {"const": "bag", "title": "Bag"}]}, "maxItems": 2},
    },
    "required": ["confirm"],
}


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("capabilities", "version", "expected"),
    [
        ({"elicitation": {}}, "2025-06-18", True),
        ({"elicitation": {}}, "2025-11-25", True),
        ({"elicitation": {"form": {}}}, "2025-11-25", True),
        ({"elicitation": {"form": {}, "url": {}}}, "2025-11-25", True),
        ({"elicitation": {"url": {}}}, "2025-11-25", False),
        ({"elicitation": {}}, "2025-03-26", False),
        ({"elicitation": {}}, None, False),
        ({}, "2025-11-25", False),
        (None, "2025-11-25", False),
        ({"elicitation": True}, "2025-11-25", False),
    ],
)
def test_capability_gate(capabilities, version, expected):
    assert client_supports_form_elicitation(capabilities, version) is expected


def test_schema_validation_accepts_the_form_subset():
    assert validate_elicitation_schema(SCHEMA) == SCHEMA
    oneof = {"type": "object", "properties": {"c": {"type": "string", "oneOf": [{"const": "#f00", "title": "Red"}]}}}
    assert validate_elicitation_schema(oneof) == oneof
    # Unknown top-level keys are dropped rather than sent to the client.
    assert "additionalProperties" not in validate_elicitation_schema({**SCHEMA, "additionalProperties": False})


@pytest.mark.parametrize(
    "schema",
    [
        None,
        {"type": "array"},
        {"type": "object", "properties": {}},
        {"type": "object", "properties": {"a": {"type": "object", "properties": {}}}},
        {"type": "object", "properties": {"a": {"type": "array", "items": {"type": "string"}}}},
        {"type": "object", "properties": {"a": {"type": "string", "enum": []}}},
        {"type": "object", "properties": {"a": {"type": "string", "enum": [1]}}},
        {"type": "object", "properties": {"a": {"type": "string", "$ref": "#/x"}}},
        {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["b"]},
    ],
)
def test_schema_validation_rejects_other_shapes(schema):
    with pytest.raises(ValueError):
        validate_elicitation_schema(schema)


def _reply(result):
    return {"jsonrpc": "2.0", "id": "x", "result": result}


def test_response_parsing():
    accepted = parse_elicitation_response(_reply({"action": "accept", "content": {"confirm": True, "seat": "aisle", "count": 2, "extras": ["meal"]}}), SCHEMA)
    assert accepted.accepted and accepted.content == {"confirm": True, "seat": "aisle", "count": 2, "extras": ["meal"]}
    for action in ("decline", "cancel"):
        result = parse_elicitation_response(_reply({"action": action, "content": {"ignored": 1}}), SCHEMA)
        assert result.action == action and result.content is None and not result.accepted


@pytest.mark.parametrize(
    "message",
    [
        {"jsonrpc": "2.0", "id": "x", "error": {"code": -32600, "message": "Elicitation not supported"}},
        _reply({"action": "maybe"}),
        _reply("accept"),
        _reply({"action": "accept", "content": []}),
        _reply({"action": "accept", "content": {}}),
        _reply({"action": "accept", "content": {"confirm": "yes"}}),
        _reply({"action": "accept", "content": {"confirm": True, "seat": "middle"}}),
        _reply({"action": "accept", "content": {"confirm": True, "count": 9}}),
        _reply({"action": "accept", "content": {"confirm": True, "count": True}}),
        _reply({"action": "accept", "content": {"confirm": True, "extras": ["meal", "bag", "meal"]}}),
        _reply({"action": "accept", "content": {"confirm": True, "extras": ["pet"]}}),
        _reply({"action": "accept", "content": {"confirm": True, "other": 1}}),
    ],
)
def test_invalid_responses_raise(message):
    with pytest.raises(ElicitationError):
        parse_elicitation_response(message, SCHEMA)


def test_request_shape_by_revision():
    old = elicitation_request("e1", "Confirm?", SCHEMA, "2025-06-18")
    assert old == {"jsonrpc": "2.0", "id": "e1", "method": "elicitation/create", "params": {"message": "Confirm?", "requestedSchema": SCHEMA}}
    assert elicitation_request("e1", "Confirm?", SCHEMA, "2025-11-25")["params"]["mode"] == "form"


# ---------------------------------------------------------------------------
# Servers
# ---------------------------------------------------------------------------

SERVER_SCRIPT = """
import asyncio, json, sys
sys.path.insert(0, {root!r})
from aioumcp import AsyncMCPServer
from umcp import ElicitationUnsupported, MCPServer
from umcp_auth import APIKeyAuthMixin

SCHEMA = {schema!r}


def outcome(result):
    return json.dumps({{"action": result.action, "content": result.content}})


class Sync(APIKeyAuthMixin, MCPServer):
    def tool_book(self, timeout: float = 30.0) -> str:
        '''Ask the user to confirm a booking.'''
        if not self.can_elicit():
            return "no-elicitation"
        try:
            return outcome(self.elicit("Confirm the booking?", SCHEMA, timeout=timeout))
        except ElicitationUnsupported as exc:
            return f"unsupported: {{exc}}"

    def tool_plain(self) -> str:
        '''A tool that never elicits.'''
        return "plain"


class Async(APIKeyAuthMixin, AsyncMCPServer):
    async def tool_book(self, timeout: float = 30.0) -> str:
        '''Ask the user to confirm a booking.'''
        if not self.can_elicit():
            return "no-elicitation"
        try:
            return outcome(await self.elicit("Confirm the booking?", SCHEMA, timeout=timeout))
        except ElicitationUnsupported as exc:
            return f"unsupported: {{exc}}"

    async def tool_plain(self) -> str:
        '''A tool that never elicits.'''
        return "plain"


if sys.argv[1] == "sync":
    Sync().run(sys.argv[2:])
else:
    asyncio.run(Async().run_async(sys.argv[2:]))
"""


def _script(tmp_path: Path) -> Path:
    script = tmp_path / "server.py"
    script.write_text(SERVER_SCRIPT.format(root=str(ROOT), schema=SCHEMA))
    return script


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("UMCP_AUTH_KEYS", None)
    return env


class Stdio:
    def __init__(self, mode: str, tmp_path: Path):
        self.process = subprocess.Popen(
            [sys.executable, str(_script(tmp_path)), mode],
            cwd=tmp_path, env=_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        self.lines: list[dict] = []
        self.ready = threading.Condition()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        for raw in self.process.stdout:
            with self.ready:
                self.lines.append(json.loads(raw))
                self.ready.notify_all()

    def send(self, message: dict) -> None:
        self.process.stdin.write((json.dumps(message) + "\n").encode())
        self.process.stdin.flush()

    def receive(self, predicate, timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        with self.ready:
            while True:
                for index, message in enumerate(self.lines):
                    if predicate(message):
                        return self.lines.pop(index)
                remaining = deadline - time.monotonic()
                assert remaining > 0, f"no matching message in {self.lines}"
                self.ready.wait(remaining)

    def reply(self, request_id) -> dict:
        return self.receive(lambda m: m.get("id") == request_id and "method" not in m)

    def server_request(self, method: str) -> dict:
        return self.receive(lambda m: m.get("method") == method)

    def initialize(self, version: str, capabilities: dict) -> None:
        self.send({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": version, "capabilities": capabilities, "clientInfo": {"name": "t", "version": "1"}}})
        assert self.reply(0)["result"]["protocolVersion"] == version
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call(self, request_id, tool: str = "book", **arguments) -> None:
        self.send({"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": tool, "arguments": arguments}})

    def close(self) -> None:
        self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)


@pytest.fixture(params=["sync", "async"])
def stdio(request, tmp_path):
    clients: list[Stdio] = []

    def start() -> Stdio:
        clients.append(Stdio(request.param, tmp_path))
        return clients[-1]

    yield start
    for client in clients:
        client.close()


def _text(response: dict) -> str:
    return response["result"]["content"][0]["text"]


@pytest.mark.parametrize(("version", "capabilities", "has_mode"), [
    ("2025-06-18", {"elicitation": {}}, False),
    ("2025-11-25", {"elicitation": {"form": {}}}, True),
])
def test_stdio_elicitation_round_trip(stdio, version, capabilities, has_mode):
    client = stdio()
    client.initialize(version, capabilities)
    client.call(1)
    request = client.server_request("elicitation/create")
    assert request["params"]["requestedSchema"] == SCHEMA
    assert request["params"]["message"] == "Confirm the booking?"
    assert ("mode" in request["params"]) is has_mode
    # The server keeps answering other requests while it waits.
    client.send({"jsonrpc": "2.0", "id": "p", "method": "ping"})
    assert client.reply("p")["result"] == {}
    client.send({"jsonrpc": "2.0", "id": request["id"], "result": {"action": "accept", "content": {"confirm": True, "seat": "window"}}})
    assert json.loads(_text(client.reply(1))) == {"action": "accept", "content": {"confirm": True, "seat": "window"}}

    client.call(2)
    request = client.server_request("elicitation/create")
    client.send({"jsonrpc": "2.0", "id": request["id"], "result": {"action": "decline"}})
    assert json.loads(_text(client.reply(2))) == {"action": "decline", "content": None}


@pytest.mark.parametrize(("version", "capabilities"), [
    ("2025-11-25", {}),
    ("2025-11-25", {"elicitation": {"url": {}}}),
    ("2025-03-26", {"elicitation": {}}),
])
def test_stdio_unsupported_clients_are_not_asked(stdio, version, capabilities):
    client = stdio()
    client.initialize(version, capabilities)
    client.call(1)
    assert _text(client.reply(1)) == "no-elicitation"
    client.call(2, "plain")
    assert _text(client.reply(2)) == "plain"
    assert not any(m.get("method") == "elicitation/create" for m in client.lines)


def test_stdio_invalid_answer_is_a_tool_error(stdio):
    client = stdio()
    client.initialize("2025-11-25", {"elicitation": {}})
    client.call(1)
    request = client.server_request("elicitation/create")
    client.send({"jsonrpc": "2.0", "id": request["id"], "result": {"action": "accept", "content": {"confirm": "yes"}}})
    reply = client.reply(1)
    assert reply["result"]["isError"] is True


def test_stdio_client_error_is_a_tool_error(stdio):
    client = stdio()
    client.initialize("2025-06-18", {"elicitation": {}})
    client.call(1)
    request = client.server_request("elicitation/create")
    client.send({"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32600, "message": "no"}})
    assert client.reply(1)["error"]["code"] == -32603


def test_stdio_cancellation_withdraws_the_elicitation(stdio):
    client = stdio()
    client.initialize("2025-11-25", {"elicitation": {}})
    client.call(7)
    request = client.server_request("elicitation/create")
    client.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7, "reason": "user"}})
    cancelled = client.server_request("notifications/cancelled")
    assert cancelled["params"]["requestId"] == request["id"]
    assert client.reply(7)["error"]["code"] == -32800
    # The stdio loop survives the cancellation.
    client.call(8, "plain")
    assert _text(client.reply(8)) == "plain"


# ---------------------------------------------------------------------------
# Streamable HTTP
# ---------------------------------------------------------------------------

class HTTPClient:
    def __init__(self, port: int, key: str, version: str = "2025-11-25"):
        self.port = port
        self.key = key
        self.version = version
        self.session: str | None = None

    def headers(self) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.key}", "MCP-Protocol-Version": self.version}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        return headers

    def post(self, body: dict) -> tuple[int, dict | None]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **self.headers()}
        connection.request("POST", "/mcp", body=json.dumps(body), headers=headers)
        response = connection.getresponse()
        payload = response.read()
        if body.get("method") == "initialize":
            self.session = response.getheader("Mcp-Session-Id")
        connection.close()
        return response.status, json.loads(payload) if payload else None

    def initialize(self, capabilities: dict) -> None:
        status, _ = self.post({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": self.version, "capabilities": capabilities, "clientInfo": {"name": "t", "version": "1"}}})
        assert status == 200 and self.session
        self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call_in_background(self, request_id, **arguments) -> dict:
        outcome: dict = {}

        def run() -> None:
            outcome["status"], outcome["body"] = self.post(
                {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": "book", "arguments": arguments}})

        outcome["thread"] = threading.Thread(target=run, daemon=True)
        outcome["thread"].start()
        return outcome


class EventStream:
    def __init__(self, client: HTTPClient):
        self.sock = socket.create_connection(("127.0.0.1", client.port), timeout=10)
        headers = {"Host": "127.0.0.1", "Accept": "text/event-stream", **client.headers()}
        request = "GET /mcp HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
        self.sock.sendall(request.encode())
        self.buffer = b""
        while b"\r\n\r\n" not in self.buffer:
            self.buffer += self.sock.recv(4096)
        head, _, self.buffer = self.buffer.partition(b"\r\n\r\n")
        assert b" 200 " in head.split(b"\r\n", 1)[0]

    def message(self) -> dict:
        while True:
            while b"\n\n" in self.buffer:
                block, _, self.buffer = self.buffer.partition(b"\n\n")
                for line in block.decode().split("\n"):
                    data = line[5:].strip() if line.startswith("data:") else ""
                    if data:  # the priming event has empty data
                        return json.loads(data)
            chunk = self.sock.recv(4096)
            assert chunk, "stream closed"
            self.buffer += chunk

    def close(self) -> None:
        self.sock.close()


@pytest.fixture(params=["sync", "async"])
def http_server(request, tmp_path):
    keys = tmp_path / "keys.json"
    keys.write_text(json.dumps({"keys": {"alice": {"key": "alice-secret"}, "bob": {"key": "bob-secret"}}}))
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, str(_script(tmp_path)), request.param, "--http", "--port", str(port), "--auth-keys", str(keys)],
        cwd=tmp_path, env=_env(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    deadline = time.monotonic() + 10
    while True:
        try:
            with closing(socket.create_connection(("127.0.0.1", port), timeout=0.2)):
                break
        except OSError:
            if process.poll() is not None or time.monotonic() > deadline:
                raise AssertionError(process.stderr.read() if process.stderr else "server did not start") from None
            time.sleep(0.05)
    yield port
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def _finished(outcome: dict) -> dict:
    outcome["thread"].join(15)
    assert outcome["status"] == 200
    return outcome["body"]


def test_http_elicitation_round_trip_is_bound_to_the_session(http_server):
    alice = HTTPClient(http_server, "alice-secret")
    alice.initialize({"elicitation": {"form": {}}})
    stream = EventStream(alice)
    pending = alice.call_in_background(1)
    request = stream.message()
    assert request["method"] == "elicitation/create" and request["params"]["mode"] == "form"

    # Another user's session cannot answer it.
    bob = HTTPClient(http_server, "bob-secret")
    bob.initialize({"elicitation": {}})
    assert bob.post({"jsonrpc": "2.0", "id": request["id"], "result": {"action": "accept", "content": {"confirm": False}}})[0] == 202
    assert pending["thread"].is_alive()

    status, _ = alice.post({"jsonrpc": "2.0", "id": request["id"], "result": {"action": "accept", "content": {"confirm": True}}})
    assert status == 202
    assert json.loads(_text(_finished(pending))) == {"action": "accept", "content": {"confirm": True}}
    stream.close()


def test_http_needs_capability_and_an_open_stream(http_server):
    plain = HTTPClient(http_server, "alice-secret")
    plain.initialize({})
    assert _text(_finished(plain.call_in_background(1))) == "no-elicitation"

    no_stream = HTTPClient(http_server, "alice-secret")
    no_stream.initialize({"elicitation": {}})
    assert _text(_finished(no_stream.call_in_background(1))).startswith("unsupported: ")

    old = HTTPClient(http_server, "alice-secret", version="2025-03-26")
    old.initialize({"elicitation": {}})
    assert _text(_finished(old.call_in_background(1))) == "no-elicitation"


def test_http_cancellation_and_timeout_withdraw_the_request(http_server):
    alice = HTTPClient(http_server, "alice-secret")
    alice.initialize({"elicitation": {}})
    stream = EventStream(alice)

    pending = alice.call_in_background(5)
    request = stream.message()
    alice.post({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 5}})
    withdrawn = stream.message()
    assert withdrawn["method"] == "notifications/cancelled" and withdrawn["params"]["requestId"] == request["id"]
    assert _finished(pending)["error"]["code"] == -32800

    pending = alice.call_in_background(6, timeout=0.3)
    request = stream.message()
    withdrawn = stream.message()
    assert withdrawn["params"] == {"requestId": request["id"], "reason": "timed out"}
    assert _finished(pending)["result"]["isError"] is True
    # A late answer is ignored.
    assert alice.post({"jsonrpc": "2.0", "id": request["id"], "result": {"action": "cancel"}})[0] == 202
    stream.close()
