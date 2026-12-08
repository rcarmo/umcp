"""Tests for generated OpenAPI/Swagger MCP servers."""

from __future__ import annotations

import json
import re
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from examples.portainer_server import (
    PortainerMCPServer,
    choose_spec_version,
)
from examples.portainer_server import (
    normalise_host as normalise_portainer_host,
)
from examples.proxmox_server import (
    ProxmoxMCPServer,
)
from examples.proxmox_server import (
    normalise_host as normalise_proxmox_host,
)
from umcp_apidoc import apidoc_to_openapi, is_apidoc_tree
from umcp_openapi import INDEXED_EXTENSION, APISpec, OpenAPIMCPServer, load_converter


def oas3_spec(base_url: str = "https://api.example.test/v1") -> dict[str, Any]:
    return {
        "openapi": "3.0.3",
        "info": {"title": "Sample API", "version": "1.2.3", "description": "Sample resources."},
        "servers": [{"url": base_url}],
        "tags": [{"name": "items", "description": "Manage inventory items"}],
        "paths": {
            "/items": {
                "get": {
                    "operationId": "ListItems",
                    "summary": "List all inventory items",
                    "tags": ["items"],
                    "parameters": [{
                        "name": "kind[]", "in": "query", "schema": {"type": "array", "items": {"type": "string"}}
                    }],
                    "responses": {"200": {"description": "OK", "content": {
                        "application/json": {"schema": {"type": "array", "items": {"type": "object"}}}
                    }}},
                },
                "post": {
                    "operationId": "CreateItem",
                    "summary": "Create an inventory item",
                    "tags": ["items"],
                    "requestBody": {"required": True, "content": {
                        "application/json": {"schema": {
                            "type": "object", "required": ["display name"], "properties": {
                                "display name": {"type": "string", "description": "Public name"},
                                "kind": {"type": "string", "enum": ["book", "game"]},
                                "active": {"type": "boolean", "default": True},
                            }
                        }}
                    }},
                    "responses": {"201": {"description": "Created"}},
                },
            },
            "/items/{item-id}": {
                "parameters": [{"name": "item-id", "in": "path", "required": True,
                                "schema": {"type": "integer", "minimum": 1}}],
                "get": {"operationId": "GetItem", "summary": "Inspect an inventory item", "tags": ["items"],
                        "responses": {"200": {"description": "OK"}}},
                "delete": {"operationId": "DeleteItem", "summary": "Delete an inventory item", "tags": ["items"],
                           "responses": {"204": {"description": "Deleted"}}},
            },
            "/indexed": {
                "post": {
                    "operationId": "Indexed",
                    "summary": "Set indexed network interfaces",
                    "requestBody": {"required": True, "content": {
                        "application/x-www-form-urlencoded": {"schema": {
                            "type": "object", "properties": {
                                "net": {"type": "object", "propertyNames": {"pattern": "^[0-9]+$"},
                                        "additionalProperties": {"type": "string"}, INDEXED_EXTENSION: True}
                            }, "additionalProperties": False
                        }}
                    }},
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
    }


@pytest.fixture
def sample_spec() -> dict[str, Any]:
    return oas3_spec()


@pytest.fixture
def sync_server(sample_spec: dict[str, Any]) -> OpenAPIMCPServer:
    return OpenAPIMCPServer(sample_spec, base_url="https://api.example.test/v1")


def direct_call(server: OpenAPIMCPServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return server.handle_tools_call(1, {"name": name, "arguments": arguments})


def result_payload(response: dict[str, Any]) -> dict[str, Any]:
    return response["result"]["structuredContent"]


class EchoHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path.endswith("/redirect"):
            self.send_response(307)
            self.send_header("Location", f"{self.server.cross_origin}/stolen")  # type: ignore[attr-defined]
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_json(200, {
            "method": self.command,
            "path": parsed.path,
            "query": parse_qs(parsed.query),
            "authorization": self.headers.get("Authorization"),
            "marker": self.headers.get("X-Marker"),
        })

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self.send_json(200, {
            "method": self.command,
            "path": self.path,
            "content_type": self.headers.get("Content-Type"),
            "body": body.decode("utf-8"),
            "authorization": self.headers.get("Authorization"),
        })

    def send_json(self, status: int, value: dict[str, Any]) -> None:
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, _format: str, *_args: Any) -> None:
        pass


@contextmanager
def http_pair(cross_origin: ThreadingHTTPServer | None = None):
    server = ThreadingHTTPServer(("127.0.0.1", 0), EchoHandler)
    target = cross_origin or server
    server.cross_origin = f"http://127.0.0.1:{target.server_port}"  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)


def test_openapi_model_and_progressive_disclosure(sync_server: OpenAPIMCPServer):
    names = {tool["name"] for tool in sync_server.discover_tools()["tools"]}
    assert names == {"search_operations", "describe_operation", "call_operation", "expose_operations", "list_operation_tags"}
    assert sync_server.api.operations["GetItem"].required_arguments == ["item-id"]
    create = sync_server.api.operations["CreateItem"]
    assert "display name" not in create.arguments
    assert "display_name" in create.arguments
    assert create.arguments["display_name"].wire == "display name"
    assert all(re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) for op in sync_server.api.operations.values()
               for name in op.arguments)

    changed: list[str] = []
    sync_server.notify_tool_list_changed = lambda: changed.append("tools")
    sync_server.notify_prompt_list_changed = lambda: changed.append("prompts")
    response = direct_call(sync_server, "describe_operation", {"operation": "GetItem"})
    assert response["result"]["structuredContent"]["listed"] is True
    assert changed == ["tools", "prompts"]
    assert "GetItem" in {tool["name"] for tool in sync_server.discover_tools()["tools"]}
    assert "use_GetItem" in {prompt["name"] for prompt in sync_server.discover_prompts()["prompts"]}

    hidden = direct_call(sync_server, "expose_operations", {"operations": ["NoSuchOperation"]})
    assert hidden["error"]["code"] == -32602


def test_search_filters_and_verb_ranking(sync_server: OpenAPIMCPServer):
    ranked = result_payload(direct_call(sync_server, "search_operations", {"query": "list items"}))
    assert ranked["operations"][0]["name"] == "ListItems"
    ranked = result_payload(direct_call(sync_server, "search_operations", {
        "query": "delete inventory", "method": "DELETE", "tag": "items"
    }))
    assert [row["name"] for row in ranked["operations"]] == ["DeleteItem"]
    empty = result_payload(direct_call(sync_server, "search_operations", {"query": "definitely absent"}))
    assert empty["operations"] == [] and "hint" in empty


def test_lru_exposure_and_auto_expose_off(sample_spec: dict[str, Any]):
    server = OpenAPIMCPServer(sample_spec, max_exposed_tools=2, auto_expose=False)
    response = direct_call(server, "describe_operation", {"operation": "GetItem"})
    assert response["result"]["structuredContent"]["listed"] is False
    assert server.exposed_operations == []
    direct_call(server, "expose_operations", {"operations": ["ListItems", "GetItem", "CreateItem"]})
    assert set(server.exposed_operations) == {"GetItem", "CreateItem"}
    server._route_tool_call({"name": "GetItem", "arguments": {"item-id": 1}})
    direct_call(server, "expose_operations", {"operations": ["ListItems"]})
    assert set(server.exposed_operations) == {"GetItem", "ListItems"}


def test_all_disclosure_and_read_only_filter(sample_spec: dict[str, Any]):
    server = OpenAPIMCPServer(sample_spec, disclosure="all", read_only=True, generate_prompts=False)
    tool_names = {tool["name"] for tool in server.discover_tools()["tools"]}
    assert tool_names & set(server.api.operations) == {"ListItems", "GetItem"}
    assert "CreateItem" not in server.api.operations
    assert server.discover_prompts()["prompts"] == []
    assert "expose_operations" not in tool_names


def test_generated_prompts(sample_spec: dict[str, Any]):
    server = OpenAPIMCPServer(sample_spec, disclosure="all")
    names = {prompt["name"] for prompt in server.discover_prompts()["prompts"]}
    assert {"api_overview", "tag_items", "use_CreateItem"} <= names
    response = server.handle_prompt_get(1, {"name": "use_CreateItem", "arguments": {"goal": "add a book"}})
    text = response["result"]["messages"][0]["content"]["text"]
    assert "add a book" in text and "confirm the intent" in text.lower()
    tag = server.handle_prompt_get(2, {"name": "tag_items", "arguments": {}})
    assert "Sample API: items" in tag["result"]["messages"][0]["content"]["text"]
    bad = server.handle_prompt_get(3, {"name": "use_CreateItem", "arguments": {"unknown": "x"}})
    assert bad["error"]["code"] == -32602


def test_prepare_request_validation_encoding_and_indexed(sample_spec: dict[str, Any]):
    with http_pair() as (_httpd, base):
        server = OpenAPIMCPServer(oas3_spec(base), base_url=base + "/v1", headers={"Authorization": "secret"})
        request = server.prepare_request(server.api.operations["CreateItem"], {
            "display_name": "A & B", "active": "true", "kind": "book"
        })
        assert request.url == base + "/v1/items"
        assert json.loads(request.body) == {"display name": "A & B", "kind": "book", "active": True}
        request = server.prepare_request(server.api.operations["ListItems"], {"kind": ["a", "b"]})
        assert parse_qs(urlsplit(request.url).query) == {"kind[]": ["a", "b"]}
        indexed = server.prepare_request(server.api.operations["Indexed"], {"net": {"0": "virtio", "12": "bridge"}})
        assert parse_qs(indexed.body.decode()) == {"net0": ["virtio"], "net12": ["bridge"]}

        with pytest.raises(ValueError, match="Unrecognized"):
            server.prepare_request(server.api.operations["GetItem"], {"unknown": 1})
        body = server.api.operations["CreateItem"].input_schema["properties"]
        body["display_name"]["maxLength"] = 4
        body["kind"]["enum"] = ["book"]
        with pytest.raises(ValueError, match="at most 4"):
            server.prepare_request(server.api.operations["CreateItem"], {"display_name": "longer", "kind": "book"})
        with pytest.raises(ValueError, match="one of"):
            server.prepare_request(server.api.operations["CreateItem"], {"display_name": "book", "kind": "game"})
        with pytest.raises(ValueError, match="numeric"):
            server.prepare_request(server.api.operations["Indexed"], {"net": {"bad": "x"}})
        with pytest.raises(ValueError, match="valid path"):
            # A string would normally be valid, but traversal is deliberately
            # kept out of path segments after type validation.
            op = server.api.operations["GetItem"]
            op.input_schema["properties"]["item-id"]["type"] = "string"
            server.prepare_request(op, {"item-id": ".."})


def test_local_http_round_trip_and_operator_headers(sample_spec: dict[str, Any]):
    with http_pair() as (_httpd, base):
        spec = oas3_spec(base + "/api")
        server = OpenAPIMCPServer(spec, headers={"Authorization": "Bearer operator", "X-Marker": "yes"})
        op = server.api.operations["GetItem"]
        prepared = server.prepare_request(op, {"item-id": 7})
        formatted = server.format_response(op, server.send_request(prepared))
        data = formatted["structuredContent"]
        assert data["path"] == "/api/items/7"
        assert data["authorization"] == "Bearer operator"
        assert data["marker"] == "yes"
        prepared = server.prepare_request(server.api.operations["CreateItem"], {"display_name": "test"})
        payload = server.format_response(server.api.operations["CreateItem"], server.send_request(prepared))["structuredContent"]
        assert payload["content_type"] == "application/json"
        assert json.loads(payload["body"]) == {"display name": "test"}


def test_cross_origin_redirect_does_not_forward_credentials():
    with http_pair() as (target, target_url):
        with http_pair(target) as (_source, source_url):
            spec = oas3_spec(source_url)
            spec["paths"]["/redirect"] = {
                "get": {"operationId": "Redirect", "summary": "Redirect", "responses": {"307": {"description": "redirect"}}}
            }
            server = OpenAPIMCPServer(spec, headers={"Authorization": "secret"})
            response = server.send_request(server.prepare_request(server.api.operations["Redirect"], {}))
            # urllib reports the rejected redirect as HTTP 307. No request
            # reaches the other origin and the credential is never forwarded.
            assert response.status == 307
            assert response.body == b""


def test_swagger2_form_and_parameter_parsing():
    spec = {
        "swagger": "2.0", "info": {"title": "Legacy", "version": "1"},
        "host": "legacy.example", "basePath": "/v2", "schemes": ["http"],
        "consumes": ["application/x-www-form-urlencoded"],
        "paths": {"/widgets/{id}": {"post": {
            "operationId": "UpdateWidget", "summary": "Update a widget", "parameters": [
                {"name": "id", "in": "path", "required": True, "type": "integer"},
                {"name": "tags", "in": "formData", "required": True, "type": "array",
                 "items": {"type": "string"}, "collectionFormat": "csv"},
            ], "responses": {"200": {"description": "OK"}}
        }}}
    }
    server = OpenAPIMCPServer(spec)
    op = server.api.operations["UpdateWidget"]
    request = server.prepare_request(op, {"id": 3, "tags": ["a", "b"]})
    assert request.url == "http://legacy.example/v2/widgets/3"
    assert parse_qs(request.body.decode()) == {"tags": ["a", "b"]}


def test_external_refs(tmp_path: Path):
    common = tmp_path / "common.json"
    common.write_text(json.dumps({"Item": {"type": "object", "required": ["id"], "properties": {
        "id": {"type": "integer"}, "name": {"type": "string"}
    }}}))
    root = tmp_path / "openapi.json"
    root.write_text(json.dumps({
        "openapi": "3.1.0", "info": {"title": "Refs", "version": "1"}, "servers": [{"url": "https://ref.test"}],
        "paths": {"/items": {"post": {"operationId": "postItem", "summary": "Post item",
            "requestBody": {"content": {"application/json": {"schema": {"$ref": "common.json#/Item"}}}},
            "responses": {"200": {"description": "OK"}}
        }}}
    }))
    op = APISpec(root).operations["postItem"]
    assert set(op.arguments) == {"id", "name"}
    assert op.arguments["id"].location == "body_property"


def test_apidoc_converter_is_generic_and_handles_indexed_parameters():
    tree = [{"path": "/nodes", "text": "nodes", "info": {
        "GET": {"name": "list", "description": "Cluster node index.", "parameters": {
            "properties": {}, "additionalProperties": 0}, "returns": {"type": "array"}}
    }, "children": [{"path": "/nodes/{node}/qemu", "text": "qemu", "info": {
        "POST": {"name": "create", "description": "Create a virtual machine.", "parameters": {
            "properties": {"node": {"type": "string"}, "net[n]": {
                "type": "string", "description": "Network devices", "typetext": "model=<enum>", "optional": 1}},
            "additionalProperties": 0}, "returns": {"type": "string"}}
    }}]}]
    assert is_apidoc_tree(tree)
    document = apidoc_to_openapi(tree, title="Test", server_url="/api")
    server = OpenAPIMCPServer(tree, converter=apidoc_to_openapi, base_url="https://api.test")
    assert document["paths"]["/nodes/{node}/qemu"]["post"]["x-apidoc-name"] == "create"
    op = server.api.operations["post_nodes_qemu"]
    request = server.prepare_request(op, {"node": "n1", "net": {"0": "virtio"}})
    assert request.url == "https://api.test/nodes/n1/qemu"
    assert parse_qs(request.body.decode()) == {"net0": ["virtio"]}
    assert server.api.search("list nodes")[0][1].name == "get_nodes"


def test_converter_import_and_bad_converter_error():
    assert load_converter("umcp_apidoc:apidoc_to_openapi") is apidoc_to_openapi
    with pytest.raises(ValueError, match="module:function"):
        load_converter("invalid")
    with pytest.raises(ValueError, match="neither OpenAPI"):
        APISpec({"custom": True})


def test_example_helpers_without_network(tmp_path: Path):
    assert normalise_proxmox_host("pve.lan") == "https://pve.lan:8006"
    assert normalise_proxmox_host("http://pve.lan:1234/path") == "http://pve.lan:1234"
    assert normalise_portainer_host("portainer.lan") == "https://portainer.lan:9443"
    assert normalise_portainer_host("http://portainer.lan:9000/api") == "http://portainer.lan:9000"
    assert choose_spec_version("2.33.6", ["2.45.4", "2.33.6", "2.30.0"]) == "2.33.6"
    assert choose_spec_version("2.40.0", ["2.45.4", "2.33.6"]) == "2.33.6"

    pve_source = tmp_path / "pve.json"
    pve_source.write_text(json.dumps([{"path": "/version", "info": {
        "GET": {"name": "version", "description": "Get version", "parameters": {"properties": {}},
                "returns": {"type": "object"}}
    }, "children": []}]))
    server = ProxmoxMCPServer("pve.test", token_id="root@pam!mcp", token_secret="secret", spec=str(pve_source),
                             verify_tls=False)
    assert server.base_url == "https://pve.test:8006/api2/json"
    assert server.serialize_scalar(True) == "1"
    assert server.api_headers["Authorization"] == "PVEAPIToken=root@pam!mcp=secret"
    assert server.transform_response(server.api.operations["get_version"], 200, {"data": [1]}) == [1]

    port_spec = tmp_path / "port.json"
    port_spec.write_text(json.dumps(oas3_spec("/api")))
    portainer = PortainerMCPServer("portainer.test:1234", api_key="ptr_test", spec=str(port_spec), verify_tls=False)
    assert portainer.base_url == "https://portainer.test:1234/api"
    assert portainer.api_headers["X-API-Key"] == "ptr_test"


def test_cli_converter_and_env(monkeypatch):
    from umcp_openapi import build_arg_parser

    args = build_arg_parser().parse_args(["--spec", "api.json", "--converter", "m:x"])
    assert args.converter == "m:x" and args.disclosure == "progressive"
    monkeypatch.setenv("TOKEN", "abc")
    from umcp_openapi import _env_pairs
    assert _env_pairs(["Authorization=TOKEN"], "--header-env") == {"Authorization": "abc"}
    with pytest.raises(SystemExit):
        _env_pairs(["bad"], "--header-env")
