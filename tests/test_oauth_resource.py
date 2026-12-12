"""OAuth resource-server support: RFC 9728 metadata, challenges and token validation."""

from __future__ import annotations

import asyncio
import base64
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import pytest

from aioumcp import AsyncMCPServer
from umcp import MCPServer
from umcp_auth import APIKeyAuthMixin, IntrospectionTokenVerifier, OAuthResourceMixin

ROOT = Path(__file__).resolve().parent.parent
RESOURCE = "https://mcp.example.test/mcp"
ISSUER = "https://auth.example.test/realms/lan"


# -- fake authorization server -------------------------------------------------


class FakeAuthorizationServer:
    """RFC 7662 introspection endpoint on loopback, with per-token call counts."""

    def __init__(self, resource: str) -> None:
        now = time.time()
        self.tokens = {
            "good": {"active": True, "aud": resource, "scope": "mcp:tools profile", "sub": "alice", "exp": now + 300},
            "noscope": {"active": True, "aud": [resource], "scope": "profile", "sub": "bob", "exp": now + 300},
            "otheraud": {"active": True, "aud": "https://other.example.test/mcp", "scope": "mcp:tools", "sub": "eve"},
            "expired": {"active": True, "aud": resource, "scope": "mcp:tools", "sub": "carol", "exp": now - 10},
            "inactive": {"active": False},
            "short": {"active": True, "aud": resource, "scope": "mcp:tools", "sub": "dan", "exp": now + 0.5},
        }
        self.calls: dict[str, int] = {}
        self.expected_auth = "Basic " + base64.b64encode(b"mcp-server:s3cret%3A").decode()
        self.mode = "json"
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
                form = parse_qs(body)
                token = form.get("token", [""])[0]
                outer.calls[token] = outer.calls.get(token, 0) + 1
                if self.headers.get("Authorization") != outer.expected_auth:
                    self.send_response(401)
                    self.end_headers()
                    return
                if outer.mode == "redirect":
                    self.send_response(307)
                    self.send_header("Location", "http://127.0.0.1:9/elsewhere")
                    self.end_headers()
                    return
                payload = b"x" * 70_000 if outer.mode == "huge" else json.dumps(outer.tokens.get(token, {"active": False})).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/introspect"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def auth_server():
    server = FakeAuthorizationServer(RESOURCE)
    yield server
    server.close()


def _verifier(auth_server: FakeAuthorizationServer, **kwargs) -> IntrospectionTokenVerifier:
    # The secret contains ':' to check RFC 6749 form-encoding of client credentials.
    return IntrospectionTokenVerifier(auth_server.url, client_id="mcp-server", client_secret="s3cret:", **kwargs)


# -- configuration and claim validation ------------------------------------------


class SyncOAuth(OAuthResourceMixin, MCPServer):
    pass


class AsyncOAuth(OAuthResourceMixin, AsyncMCPServer):
    pass


def _server(cls=SyncOAuth, verifier=lambda token: None, **kwargs):
    options = {"oauth_resource": RESOURCE, "oauth_authorization_servers": [ISSUER], "oauth_token_verifier": verifier}
    return cls(**{**options, **kwargs})


def test_configuration_is_validated():
    with pytest.raises(ValueError, match="needs oauth_resource"):
        SyncOAuth(oauth_resource=RESOURCE, oauth_authorization_servers=[ISSUER])
    with pytest.raises(ValueError, match="https"):
        _server(oauth_resource="http://mcp.example.test/mcp")
    with pytest.raises(ValueError, match="https"):
        _server(oauth_authorization_servers=["http://auth.example.test"])
    with pytest.raises(ValueError, match="query"):
        _server(oauth_resource=RESOURCE + "?x=1")
    with pytest.raises(ValueError, match="invalid OAuth scope"):
        _server(oauth_required_scopes=['bad"scope'])

    class WrongOrder(APIKeyAuthMixin, OAuthResourceMixin, MCPServer):
        pass

    with pytest.raises(TypeError, match="before APIKeyAuthMixin"):
        _server(WrongOrder)
    # Loopback resources may use plain http for local development.
    assert _server(oauth_resource="http://127.0.0.1:8000/mcp").oauth_resource == "http://127.0.0.1:8000/mcp"


def test_metadata_document_and_challenges():
    server = _server(oauth_scopes_supported=["mcp:tools", "mcp:admin"], oauth_required_scopes=["mcp:tools"])
    server.oauth_resource_name = "LAN tools"
    assert server.protected_resource_metadata() == {
        "resource": RESOURCE,
        "authorization_servers": [ISSUER],
        "bearer_methods_supported": ["header"],
        "scopes_supported": ["mcp:tools", "mcp:admin"],
        "resource_name": "LAN tools",
    }
    url = "https://mcp.example.test/.well-known/oauth-protected-resource/mcp"
    assert server.oauth_resource_metadata_url == url
    assert server.www_authenticate_challenge() == f'Bearer resource_metadata="{url}", scope="mcp:tools"'
    for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
        response = server.handle_http_request(method="GET", path=path, headers={}, body=b"", peer=None)
        assert response.status == 200 and json.loads(response.body)["resource"] == RESOURCE
    assert server.handle_http_request(method="POST", path="/.well-known/oauth-protected-resource", headers={}, body=b"", peer=None) is None
    assert server.handle_http_request(method="GET", path="/.well-known/other", headers={}, body=b"", peer=None) is None
    oauth_principal = server.oauth_principal({"aud": RESOURCE, "sub": "x", "scope": "profile"})
    assert server.forbidden_challenge(oauth_principal) == (
        f'Bearer error="insufficient_scope", scope="mcp:tools", resource_metadata="{url}"'
    )
    assert server.forbidden_challenge(None) is None


def test_claims_must_target_this_resource():
    server = _server(oauth_audiences=["mcp-client"], oauth_required_scopes=["mcp:tools"])
    now = time.time()
    accepted = [
        {"aud": RESOURCE, "sub": "a"},
        {"aud": ["https://MCP.example.test/mcp/"], "sub": "a"},  # canonical comparison
        {"aud": "mcp-client", "client_id": "svc"},  # extra audience; client_id names the principal
        {"aud": RESOURCE, "sub": "a", "exp": now + 60, "nbf": now - 60},
    ]
    for claims in accepted:
        assert server.oauth_principal(claims) is not None, claims
    rejected = [
        None,
        "token",
        {"sub": "a"},  # no audience
        {"aud": "https://other.example.test/mcp", "sub": "a"},
        {"aud": RESOURCE, "sub": "a", "active": False},
        {"aud": RESOURCE, "sub": "a", "exp": now - 1},
        {"aud": RESOURCE, "sub": "a", "nbf": now + 60},
        {"aud": RESOURCE},  # no subject or client
    ]
    for claims in rejected:
        assert server.oauth_principal(claims) is None, claims

    principal = server.oauth_principal({"aud": RESOURCE, "sub": "a", "scp": ["mcp:tools", "x"], "client_id": "c"})
    assert principal.name == "a"
    assert dict(principal.metadata) == {"auth": "oauth", "scope": "mcp:tools x", "client_id": "c"}
    assert server.authorize_request(principal, rpc_method="tools/call", tool_name="t") is True
    limited = server.oauth_principal({"aud": RESOURCE, "sub": "a", "scope": "x"})
    assert server.authorize_request(limited, rpc_method="initialize", tool_name=None) is False


def test_verifier_failures_fail_closed():
    def broken(token):
        raise RuntimeError(token)

    server = _server(verifier=broken)
    assert server.authenticate_request(method="POST", path="/mcp", headers={"authorization": "Bearer tok"}) is None
    assert server.authenticate_request(method="POST", path="/mcp", headers={}) is None


def test_async_server_supports_coroutine_and_blocking_verifiers():
    seen_threads = []

    async def coroutine_verifier(token):
        return {"aud": RESOURCE, "sub": token}

    def blocking_verifier(token):
        seen_threads.append(threading.get_ident())
        return {"aud": RESOURCE, "sub": token}

    async def failing_verifier(token):
        raise RuntimeError("boom")

    async def authenticate(verifier):
        server = _server(AsyncOAuth, verifier=verifier)
        return await server.authenticate_request_async(method="POST", path="/mcp", headers={"authorization": "Bearer ada"}, peer=None)

    assert asyncio.run(authenticate(coroutine_verifier)).name == "ada"
    assert asyncio.run(authenticate(blocking_verifier)).name == "ada"
    assert seen_threads and seen_threads[0] != threading.get_ident()  # ran off the event loop
    assert asyncio.run(authenticate(failing_verifier)) is None


# -- introspection verifier --------------------------------------------------------


def test_introspection_verifier(auth_server):
    verifier = _verifier(auth_server)
    assert verifier("good")["sub"] == "alice"
    assert verifier("good")["sub"] == "alice"
    assert auth_server.calls["good"] == 1  # cached
    assert verifier("inactive") is None and verifier("inactive") is None
    assert auth_server.calls["inactive"] == 2  # inactive results are not cached
    assert verifier("short") is not None
    time.sleep(0.6)
    assert verifier("short") is not None
    assert auth_server.calls["short"] == 2  # cache entry ended at the token's exp

    wrong_secret = IntrospectionTokenVerifier(auth_server.url, client_id="mcp-server", client_secret="nope")
    assert wrong_secret("good") is None
    auth_server.mode = "redirect"
    assert _verifier(auth_server)("good") is None
    auth_server.mode = "huge"
    assert _verifier(auth_server)("good") is None

    with pytest.raises(ValueError, match="https"):
        IntrospectionTokenVerifier("http://auth.example.test/introspect")
    with pytest.raises(ValueError, match="UMCP_TEST_MISSING_SECRET"):
        IntrospectionTokenVerifier("https://auth.example.test/introspect", client_id="x", client_secret_env="UMCP_TEST_MISSING_SECRET")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
    assert IntrospectionTokenVerifier(f"http://127.0.0.1:{closed_port}/introspect", timeout=1)("good") is None


def test_introspection_cache_is_bounded(auth_server):
    for index in range(5):
        auth_server.tokens[f"t{index}"] = {**auth_server.tokens["good"], "sub": f"user{index}"}
    verifier = _verifier(auth_server, max_cache_entries=2)
    for index in range(5):
        verifier(f"t{index}")
    assert len(verifier._cache) == 2
    verifier("t0")
    assert auth_server.calls["t0"] == 2  # evicted, fetched again


# -- end to end over HTTP ----------------------------------------------------------

SERVER_SCRIPT = '''
import asyncio, sys
from aioumcp import AsyncMCPServer
from umcp import MCPServer
from umcp_auth import APIKeyAuthMixin, IntrospectionTokenVerifier, OAuthResourceMixin

mode, port, introspection = sys.argv[1], int(sys.argv[2]), sys.argv[3]
options = dict(
    oauth_resource=f"http://127.0.0.1:{port}/mcp",
    oauth_authorization_servers=["https://auth.example.test/realms/lan"],
    oauth_token_verifier=IntrospectionTokenVerifier(introspection, client_id="mcp-server", client_secret="s3cret:"),
    oauth_scopes_supported=["mcp:tools", "profile"],
    oauth_required_scopes=["mcp:tools"],
    auth_keys={"keys": {"lan": {"key": "lan-secret"}}},
)

class Sync(OAuthResourceMixin, APIKeyAuthMixin, MCPServer):
    def tool_whoami(self) -> str:
        """Return nothing interesting."""
        return "ok"

class Async(OAuthResourceMixin, APIKeyAuthMixin, AsyncMCPServer):
    async def tool_whoami(self) -> str:
        """Return nothing interesting."""
        return "ok"

args = ["--http", "--port", str(port)]
if mode == "sync":
    Sync(**options).run(args)
else:
    asyncio.run(Async(**options).run_async(args))
'''


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(params=["sync", "async"])
def oauth_http(request, tmp_path):
    resource_port = _free_port()
    auth_server = FakeAuthorizationServer(f"http://127.0.0.1:{resource_port}/mcp")
    script = tmp_path / "oauth_server.py"
    script.write_text(SERVER_SCRIPT)
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = subprocess.Popen([sys.executable, str(script), request.param, str(resource_port), auth_server.url], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", resource_port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.05)
    else:
        proc.kill()
        pytest.fail(proc.stderr.read().decode())
    yield resource_port, auth_server
    proc.terminate()
    proc.wait(timeout=10)
    proc.stderr.close()
    auth_server.close()


def _request(port: int, method: str, path: str, token: str | None = None, body: dict | None = None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = None
    if body is not None:
        payload = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    connection.request(method, path, body=payload, headers=headers)
    response = connection.getresponse()
    data = response.read()
    connection.close()
    return response.status, response.headers, data


INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}


def test_oauth_over_http(oauth_http):
    port, auth_server = oauth_http
    resource = f"http://127.0.0.1:{port}/mcp"
    metadata_url = f"http://127.0.0.1:{port}/.well-known/oauth-protected-resource/mcp"

    for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
        status, headers, data = _request(port, "GET", path)
        assert status == 200 and headers["Content-Type"] == "application/json"
        document = json.loads(data)
        assert document["resource"] == resource
        assert document["authorization_servers"] == ["https://auth.example.test/realms/lan"]

    status, headers, _ = _request(port, "POST", "/mcp", body=INITIALIZE)
    assert status == 401
    assert headers["WWW-Authenticate"] == f'Bearer resource_metadata="{metadata_url}", scope="mcp:tools"'

    status, headers, data = _request(port, "POST", "/mcp", token="good", body=INITIALIZE)
    assert status == 200 and json.loads(data)["result"]["protocolVersion"] == "2025-11-25"
    _request(port, "POST", "/mcp", token="good", body=INITIALIZE)
    assert auth_server.calls["good"] == 1  # introspection results are cached

    for token in ("otheraud", "expired", "inactive", "unknown"):
        status, headers, _ = _request(port, "POST", "/mcp", token=token, body=INITIALIZE)
        assert status == 401, token
        assert "resource_metadata=" in headers["WWW-Authenticate"]

    status, headers, _ = _request(port, "POST", "/mcp", token="noscope", body=INITIALIZE)
    assert status == 403
    assert headers["WWW-Authenticate"] == f'Bearer error="insufficient_scope", scope="mcp:tools", resource_metadata="{metadata_url}"'

    # API keys keep working next to OAuth tokens.
    status, _, data = _request(port, "POST", "/mcp", token="lan-secret", body=INITIALIZE)
    assert status == 200 and "result" in json.loads(data)
