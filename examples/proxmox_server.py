#!/usr/bin/env python3
"""Proxmox VE as an MCP server, generated from the cluster's own API schema.

The tools and prompts are built at start-up from the ``apidoc.js`` schema
that every Proxmox VE node serves for its API viewer, so they always match
the installed version. ``umcp_apidoc`` converts that schema to OpenAPI and
``OpenAPIMCPServer`` does the rest; this subclass only adds what the schema
cannot describe: API token authentication, 1/0 booleans and unwrapping the
``{"data": ...}`` response envelope.

Configuration (flags override environment variables):

    PVE_HOST          host, host:port or URL (port 8006 is assumed)
    PVE_TOKEN_ID      API token ID, e.g. root@pam!mcp
    PVE_TOKEN_SECRET  API token secret (only read from the environment)
    PVE_SPEC          optional schema path/URL; default is the host's apidoc.js
    PVE_CA_FILE       CA bundle for the node certificate
    PVE_INSECURE=1    skip TLS verification (self-signed certificates)

Examples::

    PVE_HOST=pve.lan PVE_TOKEN_ID='root@pam!mcp' PVE_TOKEN_SECRET=... \\
        python examples/proxmox_server.py --read-only
    python examples/proxmox_server.py --host pve.lan --insecure --port 8000 --http

Transport flags (``--port``, ``--http``, ``--sse``, ...) are passed to umcp.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import sys
from functools import partial
from typing import Any
from urllib.parse import urlsplit

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from umcp_apidoc import apidoc_to_openapi  # noqa: E402
from umcp_openapi import (  # noqa: E402
    DISCLOSURE_MODES,
    APIOperation,
    AsyncOpenAPIMCPServer,
    OpenAPIMCPServer,
)

DEFAULT_PORT = 8006
SCHEMA_PATH = "/pve-docs/api-viewer/apidoc.js"
API_PREFIX = "/api2/json"


def normalise_host(host: str) -> str:
    """``pve.lan`` -> ``https://pve.lan:8006``; explicit URLs keep their port."""
    host = host.strip().rstrip("/")
    if not host:
        raise ValueError("Proxmox host is required (PVE_HOST or --host)")
    if "://" not in host:
        host = "https://" + host
    parts = urlsplit(host)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"Invalid Proxmox host: {host!r}")
    netloc = parts.netloc if parts.port else f"{parts.netloc}:{DEFAULT_PORT}"
    return f"{parts.scheme}://{netloc}"


def proxmox_converter(**overrides: Any):
    """apidoc.js -> OpenAPI with Proxmox names, prefix and auth scheme."""
    options: dict[str, Any] = {
        "title": "Proxmox VE API",
        "server_url": API_PREFIX,
        "description": (
            "Proxmox VE REST API (nodes, QEMU virtual machines, LXC containers, storage, "
            "cluster, access control). Most resources live under a node: list nodes with "
            "get_nodes first. VM and container IDs (vmid) are cluster-wide integers. "
            "Long-running actions return a task ID (UPID); poll it with get_nodes_tasks_upid_status."
        ),
        "security_schemes": {"PVEAPIToken": {"type": "apiKey", "in": "header", "name": "Authorization"}},
    }
    options.update(overrides)
    return partial(apidoc_to_openapi, **options)


class _ProxmoxBehaviour:
    """Proxmox-specific request and response handling (sync and async)."""

    def _init_proxmox(
        self,
        host: str,
        *,
        token_id: str,
        token_secret: str,
        spec: str | None = None,
        **options: Any,
    ) -> tuple[str, dict[str, Any]]:
        if not token_id or "!" not in token_id:
            raise ValueError("token_id must look like USER@REALM!TOKENID")
        if not token_secret:
            raise ValueError("token_secret is required")
        base = normalise_host(host)
        options.setdefault("server_name", "proxmox")
        options.setdefault("converter", proxmox_converter())
        options["base_url"] = base
        options["headers"] = {
            **dict(options.get("headers") or {}),
            "Authorization": f"PVEAPIToken={token_id}={token_secret}",
        }
        return spec or base + SCHEMA_PATH, options

    def serialize_scalar(self, value: Any) -> str:
        if isinstance(value, bool):
            return "1" if value else "0"
        return super().serialize_scalar(value)  # type: ignore[misc]

    def transform_response(self, op: APIOperation, status: int, data: Any) -> Any:
        if isinstance(data, dict) and "data" in data and set(data) <= {"data", "success", "total", "changes"}:
            return data["data"]
        return data

    def get_instructions(self) -> str:
        return super().get_instructions() + (  # type: ignore[misc]
            " Proxmox notes: start with get_nodes to learn node names; booleans are sent as 1/0; "
            "results are unwrapped from the {data: ...} envelope."
        )


class ProxmoxMCPServer(_ProxmoxBehaviour, OpenAPIMCPServer):
    """Synchronous Proxmox VE MCP server."""

    def __init__(self, host: str, *, token_id: str, token_secret: str, spec: str | None = None, **options: Any):
        source, options = self._init_proxmox(host, token_id=token_id, token_secret=token_secret, spec=spec, **options)
        super().__init__(source, **options)


class AsyncProxmoxMCPServer(_ProxmoxBehaviour, AsyncOpenAPIMCPServer):
    """Asynchronous Proxmox VE MCP server."""

    def __init__(self, host: str, *, token_id: str, token_secret: str, spec: str | None = None, **options: Any):
        source, options = self._init_proxmox(host, token_id=token_id, token_secret=token_secret, spec=spec, **options)
        super().__init__(source, **options)


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--host", default=os.environ.get("PVE_HOST", ""))
    parser.add_argument("--token-id", default=os.environ.get("PVE_TOKEN_ID", ""))
    parser.add_argument("--token-secret-env", default="PVE_TOKEN_SECRET",
                        help="Environment variable holding the token secret (default PVE_TOKEN_SECRET).")
    parser.add_argument("--spec", default=os.environ.get("PVE_SPEC"))
    parser.add_argument("--ca-file", default=os.environ.get("PVE_CA_FILE"))
    parser.add_argument("--insecure", action="store_true", default=_truthy(os.environ.get("PVE_INSECURE")))
    parser.add_argument("--read-only", action="store_true")
    parser.add_argument("--disclosure", choices=DISCLOSURE_MODES, default="progressive")
    parser.add_argument("--max-exposed", type=int, default=32)
    parser.add_argument("--async", dest="use_async", action="store_true")
    args, transport_args = parser.parse_known_args(argv)
    server_cls = AsyncProxmoxMCPServer if args.use_async else ProxmoxMCPServer
    try:
        server = server_cls(
            args.host,
            token_id=args.token_id,
            token_secret=os.environ.get(args.token_secret_env, ""),
            spec=args.spec,
            verify_tls=not args.insecure,
            ca_file=args.ca_file,
            read_only=args.read_only,
            disclosure=args.disclosure,
            max_exposed_tools=args.max_exposed,
        )
    except ValueError as exc:
        raise SystemExit(f"proxmox_server: {exc}") from exc
    server.run(transport_args)


if __name__ == "__main__":
    main()
