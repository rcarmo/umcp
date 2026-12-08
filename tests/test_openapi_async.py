"""Async/sync parity tests for generated OpenAPI servers."""

from __future__ import annotations

import json

import pytest
from test_openapi import http_pair, oas3_spec

from aioumcp import AsyncMCPServer
from umcp_openapi import AsyncOpenAPIMCPServer, OpenAPIMCPServer


@pytest.mark.asyncio
@pytest.mark.parametrize("async_cls", [AsyncOpenAPIMCPServer])
async def test_async_discovery_prompts_and_notifications(async_cls: type[AsyncMCPServer]):
    server = async_cls(oas3_spec())
    notifications: list[str] = []

    async def notify_tools() -> None:
        notifications.append("tools")

    async def notify_prompts() -> None:
        notifications.append("prompts")

    server.notify_tool_list_changed = notify_tools  # type: ignore[method-assign]
    server.notify_prompt_list_changed = notify_prompts  # type: ignore[method-assign]
    tools = (await server.process_request_async(json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}
    })))["result"]["tools"]
    assert {t["name"] for t in tools} == {
        "search_operations", "describe_operation", "call_operation", "expose_operations", "list_operation_tags"
    }

    response = await server.process_request_async(json.dumps({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "describe_operation", "arguments": {"operation": "ListItems"}}
    }))
    assert response["result"]["structuredContent"]["listed"] is True
    assert notifications == ["tools", "prompts"]
    assert "ListItems" in {t["name"] for t in server.discover_tools()["tools"]}

    prompt = await server.process_request_async(json.dumps({
        "jsonrpc": "2.0", "id": 3, "method": "prompts/get",
        "params": {"name": "use_ListItems", "arguments": {"goal": "inventory"}}
    }))
    assert "inventory" in prompt["result"]["messages"][0]["content"]["text"]


@pytest.mark.asyncio
async def test_async_http_call_runs_in_worker_and_matches_sync_result():
    with http_pair() as (_httpd, base):
        spec = oas3_spec(base + "/api")
        sync = OpenAPIMCPServer(spec, disclosure="all", headers={"X-Marker": "parity"})
        async_ = AsyncOpenAPIMCPServer(spec, disclosure="all", headers={"X-Marker": "parity"})

        sync_response = sync.handle_tools_call(1, {"name": "GetItem", "arguments": {"item-id": 4}})
        async_response = await async_.handle_tools_call_async(
            1, {"name": "GetItem", "arguments": {"item-id": 4}}
        )
        assert sync_response["result"]["structuredContent"] == async_response["result"]["structuredContent"]
        assert async_response["result"]["structuredContent"]["marker"] == "parity"


@pytest.mark.asyncio
async def test_async_argument_error_is_jsonrpc_invalid_params():
    server = AsyncOpenAPIMCPServer(oas3_spec())
    response = await server.handle_tools_call_async(7, {
        "name": "call_operation",
        "arguments": {"operation": "CreateItem", "arguments": {"display_name": "sample", "active": "not-a-boolean"}},
    })
    assert response["error"]["code"] == -32602
    assert "boolean" in response["error"]["message"]
