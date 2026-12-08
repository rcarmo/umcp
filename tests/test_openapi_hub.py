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
