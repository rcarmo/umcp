"""Streamable HTTP stream resumption (Last-Event-ID) in the sync and async servers."""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from umcp_shared import SSEEventStore

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Event store unit tests
# ---------------------------------------------------------------------------

def _ids(events: list[bytes]) -> list[int]:
    return [int(event.split(b"\n", 1)[0].rsplit(b".", 1)[1]) for event in events]


def test_event_store_replays_after_an_id():
    store = SSEEventStore(max_events=10, max_bytes=10_000, ttl_seconds=60)
    events = [store.append(json.dumps({"n": n}), now=0.0) for n in range(3)]
    assert events[0].startswith(f"id: {store.stream_id}.1\nevent: message\ndata: ".encode())
    assert store.last_event_id == f"{store.stream_id}.3"
    assert store.replay_after(f"{store.stream_id}.0", 1.0) == (events, False)
    assert store.replay_after(f"{store.stream_id}.2", 1.0) == (events[2:], False)
    assert store.replay_after(f"{store.stream_id}.3", 1.0) == ([], False)


@pytest.mark.parametrize("bad", ["", "nonsense", "deadbeef.1", "x.-1", "{stream}.99", "{stream}.", "{stream}.1.2"])
def test_event_store_ignores_foreign_and_malformed_ids(bad):
    store = SSEEventStore(max_events=10, max_bytes=10_000, ttl_seconds=60)
    store.append("{}", now=0.0)
    assert store.replay_after(bad.format(stream=store.stream_id), 0.0) is None


def test_event_store_stream_ids_differ():
    first = SSEEventStore(max_events=1, max_bytes=100, ttl_seconds=1)
    second = SSEEventStore(max_events=1, max_bytes=100, ttl_seconds=1)
    first.append("{}", now=0.0)
    assert second.replay_after(f"{first.stream_id}.1", 0.0) is None


def test_event_store_overflow_by_count_and_bytes():
    store = SSEEventStore(max_events=3, max_bytes=10_000, ttl_seconds=60)
    for n in range(5):
        store.append(json.dumps({"n": n}), now=0.0)
    assert len(store) == 3
    events, lost = store.replay_after(f"{store.stream_id}.0", 0.0)
    assert _ids(events) == [3, 4, 5] and lost
    events, lost = store.replay_after(f"{store.stream_id}.2", 0.0)
    assert _ids(events) == [3, 4, 5] and not lost

    small = SSEEventStore(max_events=100, max_bytes=200, ttl_seconds=60)
    for n in range(10):
        small.append(json.dumps({"pad": "x" * 40, "n": n}), now=0.0)
    retained = sum(len(event) for event in small.replay_after(f"{small.stream_id}.0", 0.0)[0])
    assert 0 < retained <= 200
    # An event larger than the whole budget is not retained.
    small.append("x" * 500, now=0.0)
    assert small.replay_after(f"{small.stream_id}.10", 0.0) == ([], True)


def test_event_store_expiry():
    store = SSEEventStore(max_events=10, max_bytes=10_000, ttl_seconds=5)
    store.append("{}", now=0.0)
    store.append("{}", now=4.0)
    events, lost = store.replay_after(f"{store.stream_id}.0", 6.0)
    assert _ids(events) == [2] and lost
    events, lost = store.replay_after(f"{store.stream_id}.0", 20.0)
    assert events == [] and lost


def test_event_store_priming_event():
    store = SSEEventStore(max_events=10, max_bytes=10_000, ttl_seconds=5)
    assert store.priming_event(None) == f"id: {store.stream_id}.0\ndata: \n\n".encode()
    store.append("{}", now=0.0)
    assert store.priming_event(2500) == f"id: {store.stream_id}.1\nretry: 2500\ndata: \n\n".encode()
    with pytest.raises(ValueError):
        SSEEventStore(max_events=0, max_bytes=1, ttl_seconds=1)


# ---------------------------------------------------------------------------
# End-to-end over real sockets
# ---------------------------------------------------------------------------

SERVER_SCRIPT = """
import asyncio, sys
sys.path[:0] = [{root!r}]
from aioumcp import AsyncMCPServer
from umcp import MCPServer
from umcp_auth import APIKeyAuthMixin
from umcp_shared import get_request_context


def configure(server):
    server.streamable_http_event_store_max_events = int(sys.argv[2])
    server.streamable_http_event_ttl_seconds = float(sys.argv[3])
    server.streamable_http_retry_ms = 500
    server.streamable_http_keepalive_seconds = float(sys.argv[4])


class Sync(APIKeyAuthMixin, MCPServer):
    def tool_emit(self, tag: str) -> str:
        '''Notify this session.'''
        self._send_notification("notifications/resources/updated", {{"uri": tag}}, {{get_request_context().session_id}})
        return "ok"

    def tool_broadcast(self, tag: str) -> str:
        '''Notify every session.'''
        self._send_notification("notifications/resources/updated", {{"uri": tag}})
        return "ok"


class Async(APIKeyAuthMixin, AsyncMCPServer):
    async def tool_emit(self, tag: str) -> str:
        '''Notify this session.'''
        await self._send_notification_async("notifications/resources/updated", {{"uri": tag}}, {{get_request_context().session_id}})
        return "ok"

    async def tool_broadcast(self, tag: str) -> str:
        '''Notify every session.'''
        await self._send_notification_async("notifications/resources/updated", {{"uri": tag}})
        return "ok"


if sys.argv[1] == "sync":
    server = Sync(); configure(server); server.run(sys.argv[5:])
else:
    server = Async(); configure(server); asyncio.run(server.run_async(sys.argv[5:]))
"""


class Client:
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

    def post(self, body: dict) -> tuple[int, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **self.headers()}
        if body.get("method") == "initialize":
            headers.pop("MCP-Protocol-Version")
        connection.request("POST", "/mcp", body=json.dumps(body), headers=headers)
        response = connection.getresponse()
        payload = response.read()
        if body.get("method") == "initialize":
            self.session = response.getheader("Mcp-Session-Id")
        connection.close()
        return response.status, payload

    def initialize(self) -> None:
        status, _ = self.post({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": self.version, "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
        assert status == 200 and self.session
        self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call(self, tool: str, tag: str) -> None:
        status, payload = self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                     "params": {"name": tool, "arguments": {"tag": tag}}})
        assert status == 200 and b'"ok"' in payload, payload

    def open_stream(self, last_event_id: str | None = None) -> EventStream:
        return EventStream(self, last_event_id)


class EventStream:
    """A raw-socket SSE reader, so tests can drop the connection abruptly."""

    def __init__(self, client: Client, last_event_id: str | None):
        self.sock = socket.create_connection(("127.0.0.1", client.port), timeout=5)
        headers = {"Host": "127.0.0.1", "Accept": "text/event-stream", **client.headers()}
        if last_event_id is not None:
            headers["Last-Event-ID"] = last_event_id
        request = "GET /mcp HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
        self.sock.sendall(request.encode())
        self.buffer = b""
        while b"\r\n\r\n" not in self.buffer:
            chunk = self.sock.recv(4096)
            if not chunk:
                break
            self.buffer += chunk
        head, _, self.buffer = self.buffer.partition(b"\r\n\r\n")
        self.status = int(head.split(b" ", 2)[1])

    def next_event(self, timeout: float = 5.0) -> dict[str, str] | None:
        """Return the next event's fields, skipping comments; None at EOF."""
        self.sock.settimeout(timeout)
        while True:
            while b"\n\n" in self.buffer:
                block, _, self.buffer = self.buffer.partition(b"\n\n")
                fields: dict[str, str] = {}
                for line in block.decode().split("\n"):
                    if line.startswith(":") or not line:
                        continue
                    name, _, value = line.partition(":")
                    fields[name] = value.removeprefix(" ")
                if fields:
                    return fields
            chunk = self.sock.recv(4096)
            if not chunk:
                return None
            self.buffer += chunk

    def message(self) -> tuple[str, str]:
        event = self.next_event()
        assert event is not None and event.get("event") == "message", event
        return event["id"], json.loads(event["data"])["params"]["uri"]

    def close(self) -> None:
        self.sock.close()


@pytest.fixture(params=["sync", "async"])
def server(request, tmp_path):
    def start(max_events: int = 16, ttl: float = 60.0, keepalive: float = 30.0) -> int:
        keys = tmp_path / "keys.json"
        keys.write_text(json.dumps({"keys": {"alice": {"key": "alice-secret"}, "bob": {"key": "bob-secret"}}}))
        script = tmp_path / "server.py"
        script.write_text(SERVER_SCRIPT.format(root=str(ROOT)))
        with closing(socket.socket()) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        env = dict(os.environ)
        env.pop("UMCP_AUTH_KEYS", None)
        process = subprocess.Popen(
            [sys.executable, str(script), request.param, str(max_events), str(ttl), str(keepalive),
             "--http", "--port", str(port), "--auth-keys", str(keys)],
            cwd=tmp_path, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        processes.append(process)
        deadline = time.monotonic() + 10
        while True:
            try:
                with closing(socket.create_connection(("127.0.0.1", port), timeout=0.2)):
                    return port
            except OSError:
                if process.poll() is not None or time.monotonic() > deadline:
                    raise AssertionError(process.stderr.read() if process.stderr else "server did not start") from None
                time.sleep(0.05)

    processes: list[subprocess.Popen] = []
    yield start
    for process in processes:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def test_resume_replays_missed_events_and_replaces_a_dead_stream(server):
    port = server()
    alice = Client(port, "alice-secret")
    alice.initialize()
    alice.call("emit", "before-stream")  # stored, but a fresh GET does not replay it

    stream = alice.open_stream()
    assert stream.status == 200
    priming = stream.next_event()
    assert priming["data"] == "" and priming["retry"] == "500"
    stream_id, _, sequence = priming["id"].rpartition(".")
    assert sequence == "1"

    alice.call("emit", "one")
    first_id, uri = stream.message()
    assert uri == "one" and first_id == f"{stream_id}.2"
    # The client loses the connection; the server has not noticed yet.
    stream.close()
    alice.call("emit", "two")
    alice.call("emit", "three")

    resumed = alice.open_stream(first_id)
    assert resumed.status == 200
    assert [resumed.message()[1] for _ in range(2)] == ["two", "three"]
    assert resumed.next_event()["id"] == f"{stream_id}.4"  # priming event
    alice.call("emit", "live")
    assert resumed.message() == (f"{stream_id}.5", "live")

    # Without a usable Last-Event-ID a second stream is still a conflict.
    assert alice.open_stream().status == 409
    assert alice.open_stream("not-an-id").status == 409
    resumed.close()


def test_idle_stream_sends_keepalives_and_stays_open(server):
    # Regression: on Python 3.10 asyncio.wait_for raised asyncio.TimeoutError,
    # which the async keepalive loop did not catch, so idle streams died.
    port = server(keepalive=0.2)
    alice = Client(port, "alice-secret")
    alice.initialize()
    stream = alice.open_stream()
    assert stream.status == 200
    stream.next_event()  # priming event
    stream.sock.settimeout(2)
    keepalives = 0
    while keepalives < 3:
        while b"\n\n" in stream.buffer:
            block, _, stream.buffer = stream.buffer.partition(b"\n\n")
            keepalives += block == b": keepalive"
        if keepalives < 3:
            chunk = stream.sock.recv(4096)
            assert chunk, "the idle stream was closed"
            stream.buffer += chunk
    alice.call("emit", "after-idle")
    assert stream.message()[1] == "after-idle"
    stream.close()


def test_resumption_is_isolated_by_session_and_principal(server):
    port = server()
    alice, alice2, bob = Client(port, "alice-secret"), Client(port, "alice-secret"), Client(port, "bob-secret")
    for client in (alice, alice2, bob):
        client.initialize()
    stream = alice.open_stream()
    alice_id = stream.next_event()["id"]
    alice.call("emit", "alice-private")
    bob.call("emit", "bob-private")
    alice2.call("emit", "alice2-private")
    assert stream.message()[1] == "alice-private"
    stream.close()

    # Another principal cannot use Alice's session at all.
    thief = Client(port, "bob-secret")
    thief.session = alice.session
    assert thief.open_stream(alice_id).status == 403
    # Alice's own other session cannot replay her first session's events.
    other = alice2.open_stream(alice_id)
    assert other.status == 200
    event = other.next_event()
    assert event["data"] == "" and not event["id"].startswith(alice_id.rpartition(".")[0])
    alice2.call("emit", "alice2-live")
    assert other.message()[1] == "alice2-live"
    other.close()

    # Broadcasts are stored per session and replay only there.
    bob_stream = bob.open_stream()
    bob_id = bob_stream.next_event()["id"]
    bob_stream.close()
    alice.call("broadcast", "everyone")
    replay = bob.open_stream(bob_id)
    assert replay.message()[1] == "everyone"
    replay.close()


def test_overflow_and_expiry_drop_old_events(server):
    port = server(max_events=3, ttl=1.0)
    alice = Client(port, "alice-secret")
    alice.initialize()
    stream = alice.open_stream()
    start = stream.next_event()["id"]
    stream.close()
    for n in range(5):
        alice.call("emit", f"n{n}")
    resumed = alice.open_stream(start)
    assert [resumed.message()[1] for _ in range(3)] == ["n2", "n3", "n4"]
    last = resumed.next_event()["id"]
    resumed.close()

    alice.call("emit", "stale")
    time.sleep(1.3)
    expired = alice.open_stream(last)
    assert expired.status == 200
    event = expired.next_event()
    assert event["data"] == ""  # only the priming event: "stale" expired
    expired.close()


def test_older_revisions_get_ids_but_no_priming_event(server):
    port = server()
    client = Client(port, "alice-secret", version="2025-03-26")
    client.initialize()
    stream = client.open_stream()
    client.call("emit", "hello")
    event_id, uri = stream.message()  # first event: no empty priming event
    assert uri == "hello" and event_id.endswith(".1")
    stream.close()


def test_resumption_can_be_disabled(server):
    port = server(max_events=0)
    client = Client(port, "alice-secret")
    client.initialize()
    stream = client.open_stream()
    client.call("emit", "hello")
    event = stream.next_event()
    assert "id" not in event and json.loads(event["data"])["params"]["uri"] == "hello"
    stream.close()
