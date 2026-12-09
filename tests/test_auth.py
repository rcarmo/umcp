"""API-key authentication mixin tests."""

from __future__ import annotations

import http.client
import io
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aioumcp import AsyncMCPServer
from umcp import MCPServer
from umcp_auth import (
    APIKeyAuthMixin,
    APIKeyConfigError,
    APIKeyStore,
    bearer_token,
    generate_key,
    hash_key,
    main,
    parse_key_config,
)

ROOT = Path(__file__).resolve().parent.parent


class KeyedServer(APIKeyAuthMixin, MCPServer):
    def tool_ping(self) -> str:
        """Reply with pong."""
        return "pong"

    def tool_delete_all(self) -> str:
        """Pretend to do something dangerous."""
        return "deleted"


class AsyncKeyedServer(APIKeyAuthMixin, AsyncMCPServer):
    async def tool_ping(self) -> str:
        """Reply with pong."""
        return "pong"


def _auth(server, key: str | None, *, header: str | None = None):
    headers = {"authorization": header if header is not None else f"Bearer {key}"} if (key or header) else {}
    return server.authenticate_request(method="POST", path="/mcp", headers=headers, peer="127.0.0.1")


def test_generate_and_hash_keys():
    key = generate_key()
    assert key.startswith("umcp_") and len(key) > 40
    assert generate_key() != key
    assert hash_key("abc") == "sha256:ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_bearer_token_parsing():
    assert bearer_token({"authorization": "Bearer abc"}) == "abc"
    assert bearer_token({"authorization": "bearer  abc "}) == "abc"
    assert bearer_token({"authorization": "Basic abc"}) is None
    assert bearer_token({"authorization": "Bearer"}) is None
    assert bearer_token({"authorization": "Bearer a b"}) is None
    assert bearer_token({}) is None


def test_config_validation_never_leaks_key_material(monkeypatch):
    monkeypatch.delenv("MISSING_KEY", raising=False)
    cases = [
        ({"keys": {"a": {}}}, "exactly one"),
        ({"keys": {"a": {"key": "x", "hash": hash_key("x")}}}, "exactly one"),
        ({"keys": {"a": {"hash": "md5:abc"}}}, "sha256"),
        ({"keys": {"a": {"key_env": "MISSING_KEY"}}}, "not set"),
        ({"keys": {"a": {"key": "same-secret"}, "b": {"key": "same-secret"}}}, "same key"),
        ({"keys": {"a b": {"key": "x"}}}, "must match"),
        ({"keys": {"a": {"key": "x", "admin": True}}}, "unrecognized"),
        ({"keys": {"a": {"key": "x", "expires": "soon"}}}, "ISO 8601"),
        ({"keys": {"a": {"key": "x", "enabled": "yes"}}}, "true or false"),
        ({"users": {}}, "unrecognized"),
        ([], "mapping"),
    ]
    for document, message in cases:
        with pytest.raises(APIKeyConfigError, match=message) as info:
            parse_key_config(document)
        assert "same-secret" not in str(info.value)


def test_plaintext_hash_env_and_disabled_entries(monkeypatch):
    monkeypatch.setenv("CI_KEY", "env-secret")
    entries = parse_key_config({"keys": {
        "plain": {"key": "plain-secret", "roles": "reader"},
        "hashed": {"hash": hash_key("hashed-secret").upper().replace("SHA256", "sha256"), "tools": ["get_*"]},
        "env": {"key_env": "CI_KEY"},
        "off": {"key": "off-secret", "enabled": False},
    }})
    by_name = {entry.name: entry for entry in entries.values()}
    assert set(by_name) == {"plain", "hashed", "env"}
    assert by_name["plain"].roles == ("reader",)
    assert by_name["hashed"].digest == hash_key("hashed-secret")
    assert by_name["env"].digest == hash_key("env-secret")


def test_authenticate_and_authorize_tools():
    server = KeyedServer(auth_keys={"keys": {
        "admin": {"key": "admin-secret", "roles": ["admin"]},
        "reader": {"key": "reader-secret", "tools": ["ping"]},
        "none": {"key": "none-secret", "tools": []},
    }})
    admin = _auth(server, "admin-secret")
    assert admin.name == "admin" and admin.roles == ("admin",)
    assert admin.metadata["auth"] == "api-key"
    reader = _auth(server, "reader-secret")
    none = _auth(server, "none-secret")
    assert _auth(server, "wrong") is None
    assert _auth(server, None) is None
    assert _auth(server, None, header="Basic admin-secret") is None

    assert server.authorize_request(admin, rpc_method="tools/call", tool_name="delete_all") is True
    assert server.authorize_request(reader, rpc_method="tools/call", tool_name="ping") is True
    assert server.authorize_request(reader, rpc_method="tools/call", tool_name="delete_all") is False
    assert server.authorize_request(reader, rpc_method="tools/list", tool_name=None) is True
    assert server.authorize_request(none, rpc_method="tools/call", tool_name="ping") is False
    assert server.authorize_request(None, rpc_method="tools/list", tool_name=None) is False


def test_expired_keys_are_rejected():
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    server = KeyedServer(auth_keys={"keys": {
        "old": {"key": "old-secret", "expires": past},
        "new": {"key": "new-secret", "expires": future},
        "dated": {"key": "dated-secret", "expires": datetime(2000, 1, 1).date()},
    }})
    assert _auth(server, "old-secret") is None
    assert _auth(server, "dated-secret") is None
    assert _auth(server, "new-secret").name == "new"


def test_no_key_source_rejects_everything(monkeypatch):
    monkeypatch.delenv("UMCP_AUTH_KEYS", raising=False)
    server = KeyedServer()
    assert _auth(server, "anything") is None
    with pytest.raises(RuntimeError, match="--http or --sse"):
        server.run_socket()


def test_environment_variable_selects_key_file(tmp_path, monkeypatch):
    path = tmp_path / "keys.json"
    path.write_text(json.dumps({"keys": {"env-file": {"key": "file-secret"}}}))
    monkeypatch.setenv("UMCP_AUTH_KEYS", str(path))
    assert _auth(KeyedServer(), "file-secret").name == "env-file"


def test_file_reload_revocation_and_fail_closed(tmp_path):
    path = tmp_path / "keys.json"
    path.write_text(json.dumps({"keys": {"a": {"key": "a-secret"}}}))
    store = APIKeyStore(path)
    assert store.lookup("a-secret").name == "a"

    def rewrite(text: str) -> None:
        path.write_text(text)
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

    rewrite(json.dumps({"keys": {"b": {"key": "b-secret"}}}))
    assert store.lookup("a-secret") is None
    assert store.lookup("b-secret").name == "b"

    rewrite("{not json")
    assert store.lookup("b-secret") is None

    rewrite(json.dumps({"keys": {"b": {"key": "b-secret"}}}))
    assert store.lookup("b-secret").name == "b"

    path.unlink()
    assert store.lookup("b-secret") is None


def test_yaml_key_file(tmp_path):
    pytest.importorskip("yaml")
    path = tmp_path / "keys.yaml"
    path.write_text(f"keys:\n  laptop:\n    hash: {hash_key('yaml-secret')}\n    expires: 2999-01-01\n")
    assert APIKeyStore(path).lookup("yaml-secret").name == "laptop"


def test_cli_generate_and_hash(monkeypatch):
    out = io.StringIO()
    with redirect_stdout(out):
        assert main(["generate", "laptop"]) == 0
    text = out.getvalue()
    key = next(line.split()[-1] for line in text.splitlines() if line.startswith("# umcp_"))
    assert f"hash: {hash_key(key)}" in text

    monkeypatch.setattr(sys, "stdin", io.StringIO(key + "\n"))
    out = io.StringIO()
    with redirect_stdout(out):
        assert main(["hash"]) == 0
    assert out.getvalue().strip() == hash_key(key)


def test_auth_keys_argument_is_consumed(tmp_path):
    path = tmp_path / "keys.json"
    path.write_text(json.dumps({"keys": {"cli": {"key": "cli-secret"}}}))
    server = KeyedServer()
    assert server._configure_from_args(["--http", "--auth-keys", str(path), "--port", "1"]) == ["--http", "--port", "1"]
    assert _auth(server, "cli-secret").name == "cli"
    with pytest.raises(ValueError, match="requires a file path"):
        server._configure_from_args(["--auth-keys"])


SERVER_SCRIPT = """
import sys
sys.path[:0] = [{root!r}, {tests!r}]
from test_auth import AsyncKeyedServer, KeyedServer
cls = AsyncKeyedServer if sys.argv[1] == "async" else KeyedServer
cls().run(sys.argv[2:])
"""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _post(port: int, body: dict, key: str | None, session: str | None = None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if session:
        headers["Mcp-Session-Id"] = session
        headers["MCP-Protocol-Version"] = "2025-03-26"
    connection.request("POST", "/mcp", body=json.dumps(body), headers=headers)
    response = connection.getresponse()
    payload = response.read()
    connection.close()
    return response, payload


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_streamable_http_end_to_end(tmp_path, mode):
    keys = tmp_path / "keys.json"
    keys.write_text(json.dumps({"keys": {
        "admin": {"hash": hash_key("admin-secret")},
        "reader": {"key": "reader-secret", "tools": []},
    }}))
    script = tmp_path / "server.py"
    script.write_text(SERVER_SCRIPT.format(root=str(ROOT), tests=str(ROOT / "tests")))
    port = _free_port()
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    env.pop("UMCP_AUTH_KEYS", None)
    process = subprocess.Popen(
        [sys.executable, str(script), mode, "--http", "--port", str(port), "--auth-keys", str(keys)],
        cwd=tmp_path, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                response, _ = _post(port, initialize, None)
                break
            except OSError:
                if process.poll() is not None or time.monotonic() > deadline:
                    raise AssertionError(process.stderr.read() if process.stderr else "server did not start") from None
                time.sleep(0.05)
        assert response.status == 401
        assert response.getheader("WWW-Authenticate") == "Bearer"
        assert _post(port, initialize, "wrong")[0].status == 401

        sessions = {}
        for name in ("admin", "reader"):
            response, _ = _post(port, initialize, f"{name}-secret")
            assert response.status == 200
            sessions[name] = response.getheader("Mcp-Session-Id")
            _post(port, {"jsonrpc": "2.0", "method": "notifications/initialized"}, f"{name}-secret", sessions[name])

        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "ping", "arguments": {}}}
        response, payload = _post(port, call, "admin-secret", sessions["admin"])
        assert response.status == 200 and b"pong" in payload
        assert _post(port, call, "reader-secret", sessions["reader"])[0].status == 403
        # A session cannot be borrowed with another client's key.
        assert _post(port, call, "reader-secret", sessions["admin"])[0].status in (403, 404)
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
