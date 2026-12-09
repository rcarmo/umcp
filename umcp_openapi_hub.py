#!/usr/bin/env python3
"""Run configured OpenAPI adapters below one Streamable HTTP listener.

A configuration file maps independent adapters to MCP paths. Each mounted
adapter keeps its own tools, prompts and disclosure state while sharing one
HTTP port::

    adapters:
      portainer:
        path: /portainer/mcp
        spec: https://api-docs.portainer.io/versions/ce/2.45.4/openapi.yaml
        base_url: https://portainer.example/api
        access_token_env: PORTAINER_API_KEY
        access_token_header: X-API-Key
        access_token_prefix: ""
        mcp_token_env: MCP_PORTAINER_TOKEN
        read_only: true

Use environment references (``${NAME}`` or ``NAME`` in an explicit ``*_env``
field) for secrets. Direct token values are accepted for controlled config
files, but are never included in errors, logs or MCP responses.

Clients can also authenticate with API keys from a :mod:`umcp_auth` key file.
Set ``auth_keys`` at the top level (a path relative to the config file, or an
inline ``keys`` mapping) and optionally restrict an adapter to named keys::

    auth_keys: keys.yaml
    adapters:
      proxmox:
        path: /proxmox/mcp
        keys: [laptop, grafana]
        ...
"""

from __future__ import annotations

import hmac
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any

from aioumcp import AsyncMCPServer
from umcp import MCPServer
from umcp_auth import APIKeyConfigError, APIKeyStore, bearer_token
from umcp_openapi import AsyncOpenAPIMCPServer, OpenAPIMCPServer, load_converter
from umcp_shared import MCPPrincipal, MCPRequestContext, get_request_context, request_target_path

__all__ = [
    "AdapterConfigError",
    "AdapterMount",
    "AsyncOpenAPIAdapterHub",
    "OpenAPIAdapterHub",
    "load_adapter_config",
]

_PATH_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
_ENV_REFERENCE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_SIMPLE_ENV = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*)$")
_ALLOWED_ADAPTER_KEYS = {
    "name", "path", "server", "spec", "converter", "options", "base_url", "headers",
    "query_params", "disclosure", "read_only", "include_tags", "exclude_tags",
    "include_operations", "exclude_operations", "max_exposed_tools", "auto_expose",
    "generate_prompts", "timeout", "verify_tls", "ca_file", "spec_headers",
    "max_response_bytes", "max_result_chars", "server_name", "access_token",
    "access_token_env", "access_token_header", "access_token_prefix", "mcp_token",
    "mcp_token_env", "keys", "enabled", "disabled",
}


class AdapterConfigError(ValueError):
    """A hub configuration is malformed or cannot be constructed safely."""


@dataclass(frozen=True, slots=True)
class AdapterMount:
    name: str
    path: str
    server: MCPServer | AsyncMCPServer
    mcp_token: str | None = None
    keys: tuple[str, ...] | None = None


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise AdapterConfigError(f"{label} must be an object")
    return dict(value)


def _string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise AdapterConfigError(f"{label} must be a non-empty string")
    return value


def _read_environment(name: Any, label: str) -> str:
    env_name = _string(name, label)
    try:
        value = os.environ[env_name]
    except KeyError as exc:
        raise AdapterConfigError(f"{label} references unset environment variable {env_name}") from exc
    if not value:
        raise AdapterConfigError(f"{label} references empty environment variable {env_name}")
    return value


def _resolve_secret(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise AdapterConfigError(f"{label} must be a non-empty string")
    match = _ENV_REFERENCE.fullmatch(value) or _SIMPLE_ENV.fullmatch(value)
    if match:
        return _read_environment(match.group(1), label)
    return value


def _normalise_path(value: Any, label: str) -> str:
    path = _string(value, label)
    if "?" in path or "#" in path:
        raise AdapterConfigError(f"{label} must not contain a query or fragment")
    if not path.startswith("/") or "//" in path:
        raise AdapterConfigError(f"{label} must be an absolute, normalised URL path")
    if path != "/":
        path = path.rstrip("/")
    return path


def load_adapter_config(
    source: str | Path | Mapping[str, Any],
) -> dict[str, Any]:
    """Load YAML/JSON adapter configuration and return a validated mapping.

    The YAML parser is optional, matching :mod:`umcp_openapi`. JSON always
    uses the standard library.
    """
    base_dir = Path.cwd()
    if isinstance(source, Mapping):
        document: Any = dict(source)
    else:
        path = Path(source).expanduser().resolve()
        base_dir = path.parent
        text = path.read_text(encoding="utf-8")
        if text.lstrip().startswith("{"):
            import json

            document = json.loads(text)
        else:
            try:
                import yaml  # type: ignore[import-not-found]
            except ImportError as exc:
                raise AdapterConfigError(
                    f"{path} looks like YAML; install PyYAML (pip install 'umcp[yaml]')"
                ) from exc
            document = yaml.safe_load(text)
    root = _mapping(document, "adapter config")
    allowed_root = {"adapters", "auth_keys"}
    unknown = sorted(set(root) - allowed_root)
    if unknown:
        raise AdapterConfigError("Unrecognized config field(s): " + ", ".join(unknown))
    adapters = root.get("adapters")
    if not isinstance(adapters, Mapping) or not adapters:
        raise AdapterConfigError("'adapters' must be a non-empty mapping")
    result: dict[str, Any] = {"adapters": {}, "auth_keys": None}
    auth_keys = root.get("auth_keys")
    if auth_keys is not None:
        if isinstance(auth_keys, Mapping):
            result["auth_keys"] = dict(auth_keys)
        else:
            key_path = Path(_resolve_secret(auth_keys, "auth_keys")).expanduser()
            result["auth_keys"] = key_path if key_path.is_absolute() else (base_dir / key_path)
    paths: dict[str, str] = {}
    for raw_name, raw_adapter in adapters.items():
        name = _string(raw_name, "adapter name")
        if not _PATH_NAME.fullmatch(name):
            raise AdapterConfigError(f"adapter name {name!r} contains unsupported characters")
        adapter = _mapping(raw_adapter, f"adapter {name}")
        unknown = sorted(set(adapter) - _ALLOWED_ADAPTER_KEYS)
        if unknown:
            raise AdapterConfigError(f"adapter {name} has unrecognized field(s): {', '.join(unknown)}")
        if adapter.get("disabled") or adapter.get("enabled") is False:
            continue
        path = _normalise_path(adapter.get("path"), f"adapter {name}.path")
        previous = paths.get(path)
        if previous is not None:
            raise AdapterConfigError(f"adapters {previous} and {name} use the same path {path}")
        paths[path] = name
        if "access_token" in adapter and "access_token_env" in adapter:
            raise AdapterConfigError(f"adapter {name}: use only one of access_token and access_token_env")
        if "mcp_token" in adapter and "mcp_token_env" in adapter:
            raise AdapterConfigError(f"adapter {name}: use only one of mcp_token and mcp_token_env")
        if "keys" in adapter:
            keys = adapter["keys"]
            if isinstance(keys, str):
                keys = [keys]
            if not isinstance(keys, list) or not all(isinstance(item, str) and item for item in keys):
                raise AdapterConfigError(f"adapter {name}.keys must be a list of key names")
            adapter = dict(adapter, keys=tuple(keys))
        result["adapters"][name] = dict(adapter, name=name, path=path)
    if not result["adapters"]:
        raise AdapterConfigError("config has no enabled adapters")
    return result


def _load_reference(reference: str) -> Any:
    module_name, separator, attribute = reference.partition(":")
    if not separator or not module_name or not attribute:
        raise AdapterConfigError("server reference must be given as module:Class")
    try:
        value = getattr(import_module(module_name), attribute)
    except (ImportError, AttributeError) as exc:
        raise AdapterConfigError(f"Cannot import server reference {reference}") from exc
    return value


def _resolve_option_value(value: Any, label: str) -> Any:
    if isinstance(value, str):
        match = _ENV_REFERENCE.fullmatch(value) or _SIMPLE_ENV.fullmatch(value)
        return _read_environment(match.group(1), label) if match else value
    if isinstance(value, Mapping):
        return {key: _resolve_option_value(item, f"{label}.{key}") for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve_option_value(item, f"{label}[{index}]") for index, item in enumerate(value)]
    return value


def _option_map(adapter: Mapping[str, Any], name: str) -> dict[str, Any]:
    options = _mapping(adapter.get("options") or {}, f"adapter {name}.options")
    options = _resolve_option_value(options, f"adapter {name}.options")
    if adapter.get("server"):
        # A custom server gets only its explicit option object.
        return options
    for field in (
        "base_url", "headers", "query_params", "disclosure", "read_only", "include_tags",
        "exclude_tags", "include_operations", "exclude_operations", "max_exposed_tools",
        "auto_expose", "generate_prompts", "timeout", "verify_tls", "ca_file", "spec_headers",
        "max_response_bytes", "max_result_chars", "server_name",
    ):
        if field in adapter:
            options[field] = _resolve_option_value(adapter[field], f"adapter {name}.{field}")
    return options


def _token_from_adapter(adapter: Mapping[str, Any], field: str, name: str) -> str | None:
    env_field = field + "_env"
    if field in adapter:
        return _resolve_secret(adapter[field], f"adapter {name}.{field}")
    if env_field in adapter:
        return _read_environment(adapter[env_field], f"adapter {name}.{env_field}")
    return None


def _build_mount(adapter: Mapping[str, Any], *, use_async: bool) -> AdapterMount:
    name = adapter["name"]
    options = _option_map(adapter, name)
    access_token = _token_from_adapter(adapter, "access_token", name)
    if access_token is not None:
        header = str(adapter.get("access_token_header") or "Authorization")
        if not header:
            raise AdapterConfigError(f"adapter {name}.access_token_header must not be empty")
        prefix = str(adapter.get("access_token_prefix", "Bearer "))
        headers = _mapping(options.get("headers") or {}, f"adapter {name}.options.headers")
        headers[header] = prefix + access_token
        options["headers"] = headers

    server_reference = adapter.get("server")
    if server_reference:
        server_type = _load_reference(_string(server_reference, f"adapter {name}.server"))
        if not isinstance(server_type, type):
            raise AdapterConfigError(f"adapter {name}.server must name a class")
        try:
            server = server_type(**options)
        except TypeError as exc:
            raise AdapterConfigError(f"adapter {name}.server options do not match the class constructor") from exc
        expected = AsyncMCPServer if use_async else MCPServer
        other = MCPServer if use_async else AsyncMCPServer
        if not isinstance(server, expected) or isinstance(server, other):
            mode = "async" if use_async else "sync"
            raise AdapterConfigError(f"adapter {name}.server is not an {mode} MCPServer")
    else:
        spec = adapter.get("spec")
        if not isinstance(spec, (str, Mapping, list)):
            raise AdapterConfigError(f"adapter {name}.spec is required for an openapi adapter")
        converter = adapter.get("converter")
        if converter is not None:
            options["converter"] = load_converter(_string(converter, f"adapter {name}.converter"))
        server_type = AsyncOpenAPIMCPServer if use_async else OpenAPIMCPServer
        server = server_type(spec, **options)
    token = _token_from_adapter(adapter, "mcp_token", name)
    return AdapterMount(name=name, path=adapter["path"], server=server, mcp_token=token, keys=adapter.get("keys"))


class _AdapterHubMixin:
    def _init_adapter_hub(
        self,
        config: str | Path | Mapping[str, Any],
        *,
        use_async: bool,
        auth_keys: str | os.PathLike[str] | Mapping[str, Any] | None = None,
    ) -> None:
        config = load_adapter_config(config)
        key_source = auth_keys if auth_keys is not None else config["auth_keys"]
        try:
            self._api_keys = APIKeyStore(key_source) if key_source is not None else None
        except (OSError, APIKeyConfigError) as exc:
            raise AdapterConfigError(f"auth_keys: {exc}") from exc
        mounts = [_build_mount(adapter, use_async=use_async) for adapter in config["adapters"].values()]
        if self._api_keys is None:
            restricted = [mount.name for mount in mounts if mount.keys is not None]
            if restricted:
                raise AdapterConfigError(f"adapter {restricted[0]}.keys needs a top-level auth_keys file")
        self._adapter_mounts = {mount.path: mount for mount in mounts}
        self._adapter_mount_order = tuple(mount.path for mount in mounts)
        self.server_name = "openapi-adapter-hub"

    @property
    def mounts(self) -> tuple[AdapterMount, ...]:
        return tuple(self._adapter_mounts[path] for path in self._adapter_mount_order)

    def is_streamable_http_endpoint(self, path: str, endpoint: str) -> bool:
        return request_target_path(path) in self._adapter_mounts

    def streamable_http_endpoint_paths(self, endpoint: str) -> tuple[str, ...]:
        return self._adapter_mount_order

    def mounted_server(self, path: str | None) -> MCPServer | AsyncMCPServer:
        route = request_target_path(path) if path else None
        mount = self._adapter_mounts.get(route)
        if mount is None and route is None and len(self._adapter_mounts) == 1:
            mount = next(iter(self._adapter_mounts.values()))
        if mount is None:
            raise AdapterConfigError(f"No adapter is mounted at {route or 'this transport'}")
        return mount.server

    def _mount_for_path(self, path: str | None) -> AdapterMount | None:
        route = request_target_path(path) if path else None
        return self._adapter_mounts.get(route)

    def authenticate_request(
        self,
        *,
        method: str,
        path: str,
        headers: Mapping[str, str],
        peer: str | None = None,
    ) -> MCPPrincipal | None:
        mount = self._mount_for_path(path)
        if mount is None:
            return None
        lowered = {key.lower(): value for key, value in headers.items()}
        supplied = lowered.get("authorization", "")
        adapter_principal = MCPPrincipal(
            name=f"adapter:{mount.name}",
            metadata={"adapter": mount.name, "path": mount.path},
        )
        if mount.mcp_token is not None and hmac.compare_digest(
            str(supplied).encode(), ("Bearer " + mount.mcp_token).encode()
        ):
            return adapter_principal
        if self._api_keys is not None:
            token = bearer_token(lowered)
            entry = self._api_keys.lookup(token) if token else None
            if entry is None or (mount.keys is not None and entry.name not in mount.keys):
                if token:
                    self.logger.warning("Rejected API key for %s from %s", mount.path, peer or "unknown peer")
                return None
            # Sessions are bound to the principal name, so include the adapter
            # to keep one key's sessions separate between mounts.
            return MCPPrincipal(
                name=f"{entry.name}@{mount.name}",
                roles=entry.roles,
                metadata={"adapter": mount.name, "path": mount.path, "auth": "api-key", "key": entry.name},
            )
        if mount.mcp_token is not None:
            return None
        return adapter_principal

    def authorize_request(
        self,
        principal: MCPPrincipal | None,
        rpc_method: str | None,
        tool_name: str | None,
    ) -> bool:
        if principal is None:
            return False
        adapter_name = principal.metadata.get("adapter")
        mount = next((item for item in self._adapter_mounts.values() if item.name == adapter_name), None)
        if mount is None:
            return False
        key_name = principal.metadata.get("key")
        if key_name is not None:
            entry = self._api_keys.entry_for(key_name) if self._api_keys is not None else None
            if entry is None or (rpc_method == "tools/call" and not entry.allows_tool(tool_name)):
                return False
        return mount.server.authorize(principal, rpc_method, {"name": tool_name} if tool_name else {})

    def _install_notification_router(self) -> None:
        for mount in self.mounts:
            child = mount.server

            def send_notification(
                method: str,
                params: dict[str, Any] | None = None,
                session_ids: set[str] | None = None,
                _hub=self,
            ) -> None:
                if session_ids is None:
                    session_id = get_request_context().session_id
                    if session_id is not None:
                        session_ids = {session_id}
                _hub._send_notification(method, params, session_ids)

            child._send_notification = send_notification  # type: ignore[method-assign]

    async def authenticate_request_async(
        self,
        *,
        method: str,
        path: str,
        headers: Mapping[str, str],
        peer: str | None = None,
    ) -> MCPPrincipal | None:
        return self.authenticate_request(method=method, path=path, headers=headers, peer=peer)

    async def authorize_request_async(
        self,
        principal: MCPPrincipal | None,
        rpc_method: str | None,
        tool_name: str | None,
    ) -> bool:
        return self.authorize_request(principal, rpc_method, tool_name)

    def get_instructions(self) -> str:
        paths = ", ".join(self._adapter_mount_order)
        return f"This endpoint hub mounts OpenAPI adapters at: {paths}."

    def get_config(self) -> dict[str, Any]:
        config = super().get_config()  # type: ignore[misc]
        config["serverInfo"]["name"] = self.server_name
        return config


class OpenAPIAdapterHub(_AdapterHubMixin, MCPServer):
    """Synchronous OpenAPI adapter hub for Streamable HTTP."""

    def __init__(
        self,
        config: str | Path | Mapping[str, Any],
        *,
        auth_keys: str | os.PathLike[str] | Mapping[str, Any] | None = None,
    ):
        MCPServer.__init__(self)
        self._init_adapter_hub(config, use_async=False, auth_keys=auth_keys)
        self._install_notification_router()

    def process_request(
        self,
        input_data: str,
        *,
        context: MCPRequestContext | None = None,
    ) -> dict[str, Any] | None:
        try:
            server = self.mounted_server(context.path if context else None)
        except AdapterConfigError:
            return None
        return server.process_request(input_data, context=context)  # type: ignore[union-attr]


class AsyncOpenAPIAdapterHub(_AdapterHubMixin, AsyncMCPServer):
    """Asynchronous OpenAPI adapter hub for Streamable HTTP."""

    def __init__(
        self,
        config: str | Path | Mapping[str, Any],
        *,
        auth_keys: str | os.PathLike[str] | Mapping[str, Any] | None = None,
    ):
        AsyncMCPServer.__init__(self)
        self._init_adapter_hub(config, use_async=True, auth_keys=auth_keys)

    async def process_request_async(
        self,
        request_data: str,
        *,
        context: MCPRequestContext | None = None,
    ) -> dict[str, Any] | None:
        try:
            server = self.mounted_server(context.path if context else None)
        except AdapterConfigError:
            return None
        return await server.process_request_async(request_data, context=context)  # type: ignore[union-attr]

    def _install_async_notification_router(self) -> None:
        for mount in self.mounts:
            child = mount.server

            async def send_notification(
                method: str,
                params: dict[str, Any] | None = None,
                session_ids: set[str] | None = None,
                _hub=self,
            ) -> None:
                if session_ids is None:
                    session_id = get_request_context().session_id
                    if session_id is not None:
                        session_ids = {session_id}
                await _hub._send_notification_async(method, params, session_ids)

            child._send_notification_async = send_notification  # type: ignore[method-assign]

    async def run_async(self, args: list[str] | None = None) -> None:
        self._install_async_notification_router()
        await super().run_async(args)
