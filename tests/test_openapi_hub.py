"""Configuration and path-routing tests for OpenAPI adapter hubs."""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_openapi import oas3_spec

from umcp_openapi_hub import (
    AdapterConfigError,
    AsyncOpenAPIAdapterHub,
    OpenAPIAdapterHub,
    load_adapter_config,
)
from umcp_shared import MCPRequestContext


def _config() -> dict[str, object]:
    return {
        "adapters": {
            "inventory": {
                "path": "/inventory/mcp",
                "spec": oas3_spec(),
                "base_url": "https://inventory.example/v1",
                "server_name": "inventory",
                "access_token": "${UPSTREAM_TOKEN}",
                "access_token_header": "X-API-Key",
                "access_token_prefix": "",
                "mcp_token": "client-one",
            },
            "secondary": {
                "path": "/secondary/mcp/",
                "spec": oas3_spec(),
                "base_url": "https://secondary.example/v1",
                "server_name": "secondary",
                "mcp_token_env": "MCP_SECONDARY_TOKEN",
                "headers": {"X-Environment": "${UPSTREAM_TOKEN}"},
                "read_only": True,
            },
        }
    }


def _rpc(method: str, request_id: int = 1, params: dict | None = None) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})


def test_load_config_validates_paths_and_duplicates(monkeypatch):
    monkeypatch.setenv("UPSTREAM_TOKEN", "upstream-secret")
    monkeypatch.setenv("MCP_SECONDARY_TOKEN", "client-two")
    loaded = load_adapter_config(_config())
    assert loaded["adapters"]["secondary"]["path"] == "/secondary/mcp"

    duplicate = _config()
    duplicate["adapters"]["secondary"]["path"] = "/inventory/mcp"
    with pytest.raises(AdapterConfigError, match="same path"):
        load_adapter_config(duplicate)
    invalid = _config()
    invalid["adapters"]["inventory"]["path"] = "inventory/mcp"
    with pytest.raises(AdapterConfigError, match="absolute"):
        load_adapter_config(invalid)
    invalid = _config()
    invalid["adapters"]["inventory"]["unknown"] = True
    with pytest.raises(AdapterConfigError, match="unrecognized"):
        load_adapter_config(invalid)


def test_sync_hub_routes_by_path_and_injects_upstream_token(monkeypatch):
    monkeypatch.setenv("UPSTREAM_TOKEN", "upstream-secret")
    monkeypatch.setenv("MCP_SECONDARY_TOKEN", "client-two")
    hub = OpenAPIAdapterHub(_config())
    assert [mount.path for mount in hub.mounts] == ["/inventory/mcp", "/secondary/mcp"]
    assert hub.is_streamable_http_endpoint("/inventory/mcp?debug=1", "/mcp") is True
    assert hub.is_streamable_http_endpoint("/missing", "/mcp") is False
    assert hub.streamable_http_endpoint_paths("/mcp") == ("/inventory/mcp", "/secondary/mcp")

    inventory = hub.mounted_server("/inventory/mcp")
    secondary = hub.mounted_server("/secondary/mcp")
    assert inventory.api_headers == {"X-API-Key": "upstream-secret"}
    assert inventory.api.server_url == "https://api.example.test/v1"
    assert inventory.base_url == "https://inventory.example/v1"
    assert secondary.api_headers == {"X-Environment": "upstream-secret"}
    assert set(inventory.api.operations) - set(secondary.api.operations) == {"CreateItem", "Indexed", "DeleteItem"}

    for path, name in (("/inventory/mcp", "inventory"), ("/secondary/mcp", "secondary")):
        response = hub.process_request(
            _rpc("initialize"),
            context=MCPRequestContext(transport="streamable-http", path=path),
        )
        assert response is not None
        assert response["result"]["serverInfo"]["name"] == name

    first = hub.process_request(
        _rpc("tools/list"),
        context=MCPRequestContext(transport="streamable-http", path="/inventory/mcp"),
    )
    second = hub.process_request(
        _rpc("tools/list"),
        context=MCPRequestContext(transport="streamable-http", path="/secondary/mcp"),
    )
    assert {tool["name"] for tool in first["result"]["tools"]} == {
        "call_operation", "describe_operation", "expose_operations", "list_operation_tags", "search_operations"
    }
    assert [tool["name"] for tool in first["result"]["tools"]] == [tool["name"] for tool in second["result"]["tools"]]

    assert hub.process_request("{}", context=MCPRequestContext(path="/missing")) is None


def test_hub_authentication_and_adapter_session_identity(monkeypatch):
    monkeypatch.setenv("UPSTREAM_TOKEN", "upstream-secret")
    monkeypatch.setenv("MCP_SECONDARY_TOKEN", "client-two")
    hub = OpenAPIAdapterHub(_config())
    first = hub.authenticate_request(
        method="POST", path="/inventory/mcp", headers={"authorization": "Bearer client-one"}
    )
    second = hub.authenticate_request(
        method="POST", path="/secondary/mcp", headers={"Authorization": "Bearer client-two"}
    )
    assert first and first.metadata["adapter"] == "inventory"
    assert second and second.metadata["adapter"] == "secondary"
    assert first.name != second.name  # A session cannot migrate between mounts.
    assert hub.authenticate_request(
        method="POST", path="/inventory/mcp", headers={"authorization": "Bearer wrong"}
    ) is None
    assert hub.authenticate_request(
        method="POST", path="/inventory/mcp", headers={}
    ) is None
    assert hub.authenticate_request(
        method="POST", path="/missing", headers={"authorization": "Bearer client-one"}
    ) is None


@pytest.mark.asyncio
async def test_async_hub_matches_sync_routing(monkeypatch):
    monkeypatch.setenv("UPSTREAM_TOKEN", "upstream-secret")
    monkeypatch.setenv("MCP_SECONDARY_TOKEN", "client-two")
    sync = OpenAPIAdapterHub(_config())
    async_hub = AsyncOpenAPIAdapterHub(_config())
    context = MCPRequestContext(transport="streamable-http", path="/inventory/mcp")
    sync_result = sync.process_request(_rpc("initialize"), context=context)
    async_result = await async_hub.process_request_async(_rpc("initialize"), context=context)
    assert sync_result == async_result
    principal = await async_hub.authenticate_request_async(
        method="POST", path="/inventory/mcp", headers={"Authorization": "Bearer client-one"}
    )
    assert principal and principal.name == "adapter:inventory"


def test_yaml_file_and_environment_token_errors(tmp_path: Path, monkeypatch):
    pytest.importorskip("yaml")
    path = tmp_path / "adapters.yaml"
    path.write_text("""
adapters:
  local:
    path: /local/mcp
    spec: /tmp/example-openapi.json
    access_token_env: MISSING_UPSTREAM
    mcp_token_env: MISSING_MCP
""")
    loaded = load_adapter_config(path)
    assert loaded["adapters"]["local"]["access_token_env"] == "MISSING_UPSTREAM"
    with pytest.raises(AdapterConfigError, match="unset environment"):
        OpenAPIAdapterHub(path)


def test_hub_streamable_http_mount_and_auth(tmp_path: Path):
    spec_path = tmp_path / "openapi.json"
    spec_path.write_text(json.dumps(oas3_spec()))
    config_path = tmp_path / "adapters.json"
    config_path.write_text(json.dumps({"adapters": {
        "inventory": {
            "path": "/inventory/mcp",
            "spec": str(spec_path),
            "base_url": "https://inventory.example/v1",
            "server_name": "inventory",
            "mcp_token": "mounted-client",
        }
    }}))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path.cwd())
    process = subprocess.Popen(
        [sys.executable, "-m", "umcp_openapi", "--config", str(config_path), "--http", "--port", str(port)],
        cwd=Path.cwd(),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                connection.request("GET", "/inventory/mcp")
                response = connection.getresponse()
                assert response.status in (400, 401, 406)
                response.read()
                connection.close()
                break
            except (ConnectionRefusedError, TimeoutError, OSError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

        headers = {
            "Authorization": "Bearer mounted-client",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        bad = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        bad.request("POST", "/inventory/mcp", body=_rpc("initialize"), headers={**headers, "Authorization": "Bearer wrong"})
        bad_response = bad.getresponse()
        assert bad_response.status == 401
        bad_response.read()
        bad.close()

        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("POST", "/inventory/mcp", body=_rpc("initialize"), headers=headers)
        response = connection.getresponse()
        assert response.status == 200
        session_id = response.getheader("Mcp-Session-Id")
        payload = json.loads(response.read())
        connection.close()
        assert session_id and payload["result"]["serverInfo"]["name"] == "inventory"

        request_headers = {
            **headers,
            "Mcp-Session-Id": session_id,
            "MCP-Protocol-Version": payload["result"]["protocolVersion"],
        }
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("POST", "/inventory/mcp", body=_rpc("tools/list", 2), headers=request_headers)
        response = connection.getresponse()
        tools = json.loads(response.read())["result"]["tools"]
        connection.close()
        assert "search_operations" in {tool["name"] for tool in tools}
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def test_cli_accepts_exactly_spec_or_config_and_config_needs_http():
    from umcp_openapi import build_arg_parser, main

    parser = build_arg_parser()
    parsed, remaining = parser.parse_known_args(["--config", "adapters.yaml", "--http"])
    assert parsed.config == "adapters.yaml" and remaining == ["--http"]
    with pytest.raises(SystemExit, match="exactly one"):
        main(["--http"])
    with pytest.raises(SystemExit, match="requires --http"):
        main(["--config", "adapters.yaml"])
    with pytest.raises(SystemExit, match="requires --http"):
        main(["--config", "adapters.yaml", "--transport", "sse"])
    with pytest.raises(SystemExit, match="exactly one"):
        main(["--config", "adapters.yaml", "--spec", "openapi.json", "--http"])


def _keyed_config(spec, keys) -> dict[str, object]:
    return {
        "auth_keys": keys,
        "adapters": {
            "inventory": {"path": "/inventory/mcp", "spec": spec, "server_name": "inventory", "mcp_token": "legacy-token"},
            "secondary": {"path": "/secondary/mcp", "spec": spec, "server_name": "secondary", "keys": ["admin"]},
        },
    }


KEYS = {"keys": {
    "admin": {"key": "admin-secret", "roles": ["admin"]},
    "reader": {"key": "reader-secret", "tools": ["search_operations"]},
}}


@pytest.mark.parametrize("hub_cls", [OpenAPIAdapterHub, AsyncOpenAPIAdapterHub])
def test_hub_api_keys_restrict_adapters_and_tools(hub_cls):
    hub = hub_cls(_keyed_config(oas3_spec(), KEYS))

    def auth(path, value):
        return hub.authenticate_request(method="POST", path=path, headers={"Authorization": value} if value else {})

    admin_inventory = auth("/inventory/mcp", "Bearer admin-secret")
    admin_secondary = auth("/secondary/mcp", "Bearer admin-secret")
    reader = auth("/inventory/mcp", "Bearer reader-secret")
    assert admin_inventory.name == "admin@inventory" and admin_inventory.roles == ("admin",)
    # One key gets a distinct principal per mount, so sessions stay isolated.
    assert admin_secondary.name == "admin@secondary"
    assert reader.metadata["key"] == "reader"
    # The adapter's mcp_token still works alongside the key file.
    assert auth("/inventory/mcp", "Bearer legacy-token").name == "adapter:inventory"
    # Restricted adapter: only listed keys; no mcp_token fallback; no anonymous access.
    assert auth("/secondary/mcp", "Bearer reader-secret") is None
    assert auth("/secondary/mcp", "Bearer legacy-token") is None
    assert auth("/secondary/mcp", None) is None
    assert auth("/inventory/mcp", "Bearer wrong") is None

    assert hub.authorize_request(reader, rpc_method="tools/call", tool_name="search_operations") is True
    assert hub.authorize_request(reader, rpc_method="tools/call", tool_name="call_operation") is False
    assert hub.authorize_request(reader, rpc_method="tools/list", tool_name=None) is True
    assert hub.authorize_request(admin_inventory, rpc_method="tools/call", tool_name="call_operation") is True


def test_hub_auth_keys_file_is_relative_to_config(tmp_path: Path):
    (tmp_path / "keys.json").write_text(json.dumps(KEYS))
    config = tmp_path / "adapters.json"
    config.write_text(json.dumps(_keyed_config(oas3_spec(), "keys.json")))
    hub = OpenAPIAdapterHub(config)
    assert hub.authenticate_request(method="POST", path="/secondary/mcp", headers={"authorization": "Bearer admin-secret"})

    override = tmp_path / "other.json"
    override.write_text(json.dumps({"keys": {"admin": {"key": "override-secret"}}}))
    hub = OpenAPIAdapterHub(config, auth_keys=override)
    assert hub.authenticate_request(method="POST", path="/secondary/mcp", headers={"authorization": "Bearer admin-secret"}) is None
    assert hub.authenticate_request(method="POST", path="/secondary/mcp", headers={"authorization": "Bearer override-secret"})


def test_hub_auth_config_errors(tmp_path: Path):
    config = _keyed_config(oas3_spec(), None)
    del config["auth_keys"]
    with pytest.raises(AdapterConfigError, match="needs a top-level auth_keys"):
        OpenAPIAdapterHub(config)
    with pytest.raises(AdapterConfigError, match="auth_keys"):
        OpenAPIAdapterHub(_keyed_config(oas3_spec(), str(tmp_path / "missing.yaml")))
    with pytest.raises(AdapterConfigError, match="auth_keys: key admin"):
        OpenAPIAdapterHub(_keyed_config(oas3_spec(), {"keys": {"admin": {"hash": "bad"}}}))
    bad = _keyed_config(oas3_spec(), KEYS)
    bad["adapters"]["secondary"]["keys"] = [1]
    with pytest.raises(AdapterConfigError, match="list of key names"):
        load_adapter_config(bad)


def test_openapi_cli_auth_keys_end_to_end(tmp_path: Path):
    spec_path = tmp_path / "openapi.json"
    spec_path.write_text(json.dumps(oas3_spec()))
    keys = tmp_path / "keys.json"
    keys.write_text(json.dumps(KEYS))
    config_path = tmp_path / "adapters.json"
    config_path.write_text(json.dumps({"adapters": _keyed_config(str(spec_path), None)["adapters"]}))
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent.parent))
    commands = {
        "hub": ["--config", str(config_path)],
        "spec": ["--spec", str(spec_path)],
    }
    for label, selection in commands.items():
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        process = subprocess.Popen(
            [sys.executable, "-m", "umcp_openapi", *selection, "--auth-keys", str(keys), "--http", "--port", str(port)],
            cwd=tmp_path, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        path = "/secondary/mcp" if label == "hub" else "/mcp"

        def post(key, port=port, path=path):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            if key:
                headers["Authorization"] = f"Bearer {key}"
            connection.request("POST", path, body=_rpc("initialize"), headers=headers)
            response = connection.getresponse()
            response.read()
            connection.close()
            return response.status

        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    status = post(None)
                    break
                except OSError:
                    if process.poll() is not None or time.monotonic() > deadline:
                        raise AssertionError(process.stderr.read() if process.stderr else label) from None
                    time.sleep(0.05)
            assert status == 401, label
            assert post("admin-secret") == 200, label
            assert post("reader-secret") == (401 if label == "hub" else 200), label
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
