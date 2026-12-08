#!/usr/bin/env python3
"""Portainer as an MCP server, generated from Portainer's published OpenAPI spec.

At start-up the server asks Portainer for its version (``GET /api/status``,
no credentials needed) and loads the matching specification from
https://api-docs.portainer.io. The specification is split across many YAML
files; ``umcp_openapi`` follows the ``$ref`` links, so PyYAML is required
(``pip install 'umcp[yaml]'``). The subclass only adds authentication with a
Portainer access token (``X-API-Key``) and host normalisation.

Portainer proxies the Docker and Kubernetes APIs under
``/endpoints/{id}/docker`` and ``/endpoints/{id}/kubernetes``. Those proxied
APIs are not part of Portainer's specification, so they are not exposed here.

Configuration (flags override environment variables):

    PORTAINER_URL       host, host:port or URL (https and port 9443 are assumed)
    PORTAINER_API_KEY   access token (only read from the environment)
    PORTAINER_SPEC      optional spec path/URL instead of the version lookup
    PORTAINER_EDITION   ce (default) or ee
    PORTAINER_CA_FILE   CA bundle for the Portainer certificate
    PORTAINER_INSECURE=1  skip TLS verification (self-signed certificates)

Example::

    PORTAINER_URL=portainer.lan PORTAINER_API_KEY=ptr_... \\
        python examples/portainer_server.py --insecure --read-only

Transport flags (``--port``, ``--http``, ``--sse``, ...) are passed to umcp.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys
from typing import Any
from urllib.parse import urlsplit
from urllib.request import Request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from umcp_openapi import (  # noqa: E402
    DISCLOSURE_MODES,
    AsyncOpenAPIMCPServer,
    OpenAPIMCPServer,
)
from umcp_openapi import _make_ssl_context as make_ssl_context  # noqa: E402

DEFAULT_PORT = 9443
DOCS_URL = "https://api-docs.portainer.io"
EDITIONS = ("ce", "ee")


def normalise_host(host: str) -> str:
    """``portainer.lan`` -> ``https://portainer.lan:9443``; URLs keep their port."""
    host = host.strip().rstrip("/")
    if not host:
        raise ValueError("Portainer URL is required (PORTAINER_URL or --url)")
    if "://" not in host:
        host = "https://" + host
    parts = urlsplit(host)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"Invalid Portainer URL: {host!r}")
    netloc = parts.netloc if parts.port else f"{parts.netloc}:{DEFAULT_PORT}"
    path = parts.path.rstrip("/")
    if path.endswith("/api"):
        path = path[:-4]
    return f"{parts.scheme}://{netloc}{path}"


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", version)[:3])


def choose_spec_version(server_version: str, published: list[str]) -> str:
    """Pick the published spec for ``server_version``.

    Uses an exact match, otherwise the newest published version that is not
    newer than the server, otherwise the oldest published version.
    """
    if not published:
        raise ValueError("No published Portainer API versions")
    if server_version in published:
        return server_version
    ordered = sorted(published, key=_version_key)
    target = _version_key(server_version)
    older = [v for v in ordered if _version_key(v) <= target]
    return older[-1] if older else ordered[0]


def resolve_spec_url(
    base_url: str,
    *,
    edition: str = "ce",
    docs_url: str = DOCS_URL,
    verify_tls: bool = True,
    ca_file: str | None = None,
    timeout: float = 30.0,
    opener: Any = None,
) -> str:
    """Return the specification URL that matches the Portainer server."""
    if edition not in EDITIONS:
        raise ValueError(f"edition must be one of {EDITIONS}")
    from urllib.request import HTTPSHandler, build_opener

    opener = opener or build_opener(HTTPSHandler(context=make_ssl_context(verify_tls, ca_file)))

    def get_json(url: str) -> Any:
        request = Request(url, headers={"Accept": "application/json", "User-Agent": "umcp-portainer"})
        with opener.open(request, timeout=timeout) as response:
            return json.loads(response.read(1_000_000))

    status = get_json(f"{base_url}/api/status")
    server_version = str(status.get("Version") or "") if isinstance(status, dict) else ""
    if not server_version:
        raise ValueError("Portainer /api/status did not report a version")
    index = get_json(f"{docs_url}/{edition}-versions.json")
    files = {str(item["id"]): str(item["file"]) for item in index if isinstance(item, dict) and "id" in item}
    version = choose_spec_version(server_version, list(files))
    return f"{docs_url}/{files[version]}"


class _PortainerBehaviour:
    def _init_portainer(
        self,
        url: str,
        *,
        api_key: str,
        spec: str | None = None,
        edition: str = "ce",
        **options: Any,
    ) -> tuple[str, dict[str, Any]]:
        if not api_key:
            raise ValueError("api_key is required")
        base = normalise_host(url)
        options.setdefault("server_name", "portainer")
        options["base_url"] = base
        options["headers"] = {**dict(options.get("headers") or {}), "X-API-Key": api_key}
        source = spec or resolve_spec_url(
            base,
            edition=edition,
            verify_tls=options.get("verify_tls", True),
            ca_file=options.get("ca_file"),
        )
        return source, options

    def get_instructions(self) -> str:
        return super().get_instructions() + (  # type: ignore[misc]
            " Portainer notes: environments are called endpoints in the API (EndpointList); "
            "most Docker, stack and Kubernetes operations need an endpoint id."
        )


class PortainerMCPServer(_PortainerBehaviour, OpenAPIMCPServer):
    """Synchronous Portainer MCP server."""

    def __init__(self, url: str, *, api_key: str, spec: str | None = None, edition: str = "ce", **options: Any):
        source, options = self._init_portainer(url, api_key=api_key, spec=spec, edition=edition, **options)
        super().__init__(source, **options)


class AsyncPortainerMCPServer(_PortainerBehaviour, AsyncOpenAPIMCPServer):
    """Asynchronous Portainer MCP server."""

    def __init__(self, url: str, *, api_key: str, spec: str | None = None, edition: str = "ce", **options: Any):
        source, options = self._init_portainer(url, api_key=api_key, spec=spec, edition=edition, **options)
        super().__init__(source, **options)


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--url", default=os.environ.get("PORTAINER_URL", ""))
    parser.add_argument("--api-key-env", default="PORTAINER_API_KEY",
                        help="Environment variable holding the access token (default PORTAINER_API_KEY).")
    parser.add_argument("--spec", default=os.environ.get("PORTAINER_SPEC"))
    parser.add_argument("--edition", choices=EDITIONS, default=os.environ.get("PORTAINER_EDITION", "ce"))
    parser.add_argument("--ca-file", default=os.environ.get("PORTAINER_CA_FILE"))
    parser.add_argument("--insecure", action="store_true", default=_truthy(os.environ.get("PORTAINER_INSECURE")))
    parser.add_argument("--read-only", action="store_true")
    parser.add_argument("--disclosure", choices=DISCLOSURE_MODES, default="progressive")
    parser.add_argument("--max-exposed", type=int, default=32)
    parser.add_argument("--async", dest="use_async", action="store_true")
    args, transport_args = parser.parse_known_args(argv)
    server_cls = AsyncPortainerMCPServer if args.use_async else PortainerMCPServer
    try:
        server = server_cls(
            args.url,
            api_key=os.environ.get(args.api_key_env, ""),
            spec=args.spec,
            edition=args.edition,
            verify_tls=not args.insecure,
            ca_file=args.ca_file,
            read_only=args.read_only,
            disclosure=args.disclosure,
            max_exposed_tools=args.max_exposed,
        )
    except (ValueError, OSError) as exc:
        raise SystemExit(f"portainer_server: {exc}") from exc
    server.run(transport_args)


if __name__ == "__main__":
    main()
