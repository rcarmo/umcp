#!/usr/bin/env python3
"""Convert ``apidoc`` schema trees to OpenAPI 3 for :mod:`umcp_openapi`.

Some APIs publish their reference as a tree of path nodes rather than as an
OpenAPI document: Proxmox VE, Proxmox Backup Server and Proxmox Mail Gateway
ship it as ``apidoc.js`` (``const apiSchema = [...]``) for their API viewers.
Each node has a ``path``, optional ``children``, and an ``info`` map of HTTP
methods to definitions with ``parameters`` and ``returns`` JSON schemas.

The conversion is driven entirely by the loaded tree:

* Operation IDs come from the HTTP method and path
  (``POST /nodes/{node}/qemu/{vmid}/status/start`` becomes
  ``post_nodes_qemu_status_start``); the tree's own method name is kept as
  ``x-apidoc-name``.
* Tags are the first two static path segments (``nodes/qemu``). A tag's
  description is the description of the ``GET`` on the tag's own path.
* ``{name}`` path segments become path parameters. Other parameters go in
  the query string for ``GET``/``DELETE`` and in a form-encoded body for
  ``POST``/``PUT``.
* Parameter families such as ``net[n]`` become one object argument keyed by
  index, marked with ``x-umcp-indexed``: ``{"net": {"0": "..."}}`` is sent
  as ``net0=...``.
* Compound "property string" formats are described with the tree's own
  ``typetext`` grammar. Perl regular expressions are not copied into JSON
  Schema ``pattern`` because clients cannot compile them.

Only JSON is read; nothing in the JavaScript file is executed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from typing import Any

__all__ = ["apidoc_to_openapi", "is_apidoc_tree"]

INDEXED_EXTENSION = "x-umcp-indexed"  # mirrors umcp_openapi.INDEXED_EXTENSION
_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH")
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})
_JSON_TYPES = frozenset({"string", "integer", "number", "boolean", "array", "object", "null"})
_INDEXED = re.compile(r"^(?P<base>[A-Za-z0-9_-]+)\[n\]$")
_PATH_PARAM = re.compile(r"\{([^}/]+)\}")
_MAX_TYPETEXT = 1000
_MAX_PROPERTY_DEPTH = 4


def is_apidoc_tree(document: Any) -> bool:
    """True when ``document`` looks like an apidoc schema tree."""
    return (
        isinstance(document, list)
        and bool(document)
        and all(isinstance(node, Mapping) and isinstance(node.get("path"), str) for node in document)
        and any("info" in node or "children" in node for node in document)
    )


def _walk(nodes: Any) -> Iterator[Mapping[str, Any]]:
    for node in nodes or ():
        if isinstance(node, Mapping):
            yield node
            yield from _walk(node.get("children"))


def _first_sentence(text: str, limit: int = 200) -> str:
    text = " ".join(text.split())
    match = re.match(r"(.+?[.!?])(\s|$)", text)
    sentence = match.group(1) if match else text
    if len(sentence) > limit:
        sentence = sentence[: limit - 1].rstrip() + "…"
    return sentence


def _flag(value: Any) -> bool:
    return value not in (None, 0, "0", False, "")


def _typetext_is_informative(spec: Mapping[str, Any]) -> bool:
    typetext = spec.get("typetext")
    if not isinstance(typetext, str) or not typetext:
        return False
    trivial = {f"<{spec.get('type')}>", "<1|0>", "<string>", "<integer>", "<number>", "<boolean>"}
    return typetext not in trivial


def _schema(spec: Mapping[str, Any], depth: int = 0) -> dict[str, Any]:
    """Convert one apidoc JSON schema fragment to JSON Schema."""
    schema: dict[str, Any] = {}
    spec_type = spec.get("type")
    if spec_type in _JSON_TYPES:
        schema["type"] = spec_type
    notes: list[str] = []
    description = str(spec.get("description") or spec.get("verbose_description") or "").strip()
    if isinstance(spec.get("oneOf"), list):
        variants = [_schema(v, depth + 1) for v in spec["oneOf"] if isinstance(v, Mapping)]
        if variants:
            schema["anyOf"] = variants
            schema.pop("type", None)
    for key in ("enum", "minimum", "maximum", "minLength", "maxLength"):
        if key in spec:
            schema[key] = spec[key]
    if "default" in spec:
        default = spec["default"]
        if spec_type == "boolean" and default in (0, 1, "0", "1"):
            default = bool(int(default))
        schema["default"] = default
    fmt = spec.get("format")
    if isinstance(fmt, Mapping):
        if _typetext_is_informative(spec):
            notes.append(f"Format: {spec['typetext'][:_MAX_TYPETEXT]}")
        for key, sub in fmt.items():
            if isinstance(sub, Mapping) and isinstance(sub.get("enum"), list) and _flag(sub.get("default_key")):
                notes.append(f"{key} values: {'|'.join(map(str, sub['enum']))}")
    elif _typetext_is_informative(spec):
        notes.append(f"Format: {str(spec['typetext'])[:_MAX_TYPETEXT]}")
    elif isinstance(fmt, str) and fmt:
        notes.append(f"Format: {fmt}")
    if spec_type == "array" and isinstance(spec.get("items"), Mapping):
        schema["items"] = _schema(spec["items"], depth + 1)
    if spec_type == "object" and isinstance(spec.get("properties"), Mapping):
        if depth >= _MAX_PROPERTY_DEPTH:
            notes.append("Nested properties omitted.")
        else:
            properties = {k: _schema(v, depth + 1) for k, v in spec["properties"].items() if isinstance(v, Mapping)}
            schema["properties"] = properties
            required = [k for k, v in spec["properties"].items() if isinstance(v, Mapping) and not _flag(v.get("optional"))]
            if required:
                schema["required"] = required
    if isinstance(spec.get("instance-types"), list) and spec.get("type-property"):
        notes.append(f"Only when {spec['type-property']} is {'|'.join(map(str, spec['instance-types']))}.")
    if spec.get("requires"):
        notes.append(f"Requires: {spec['requires']}.")
    if _flag(spec.get("sensitive")):
        schema["writeOnly"] = True
    if notes:
        description = " ".join(filter(None, [description, *notes]))
    if description:
        schema["description"] = description
    return schema


def _parameter_schema(name: str, spec: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Return ``(wire name, schema)``; indexed families become index-keyed objects."""
    schema = _schema(spec)
    match = _INDEXED.match(name)
    if not match:
        return name, schema
    base = match.group("base")
    item = dict(schema)
    item_description = item.pop("description", "")
    return base, {
        "type": "object",
        "description": (
            f"{item_description} Indexed: keys are numbers, e.g. {{\"0\": ...}} is sent as {base}0."
        ).strip(),
        "propertyNames": {"pattern": "^[0-9]+$"},
        "additionalProperties": item,
        INDEXED_EXTENSION: True,
    }


def _static_segments(path: str) -> list[str]:
    return [segment for segment in path.strip("/").split("/") if segment and not segment.startswith("{")]


def _operation_id(method: str, path: str) -> str:
    """``POST /nodes/{node}/qemu/{vmid}/status/start`` -> ``post_nodes_qemu_status_start``.

    A trailing path parameter is kept (``get_nodes_qemu_vmid``) so item and
    collection operations on the same resource stay distinct.
    """
    segments = _static_segments(path)
    last = path.rstrip("/").rsplit("/", 1)[-1]
    if last.startswith("{") and last.endswith("}"):
        segments.append(last[1:-1])
    words = "_".join([method.lower(), *segments]) or method.lower()
    return re.sub(r"[^A-Za-z0-9_]+", "_", words).strip("_")


def _tag(path: str) -> str:
    static = _static_segments(path)
    return "/".join(static[:2]) or "root"


def _permissions_text(permissions: Any) -> str:
    if not isinstance(permissions, Mapping):
        return ""
    parts: list[str] = []
    if permissions.get("description"):
        parts.append(" ".join(str(permissions["description"]).split()))
    if permissions.get("check"):
        parts.append("Check: " + json.dumps(permissions["check"], separators=(",", ":")))
    if permissions.get("user") and not permissions.get("check"):
        parts.append(f"User: {permissions['user']}")
    return " ".join(parts)


def _operation(path: str, method: str, info: Mapping[str, Any]) -> dict[str, Any]:
    params_spec = info.get("parameters") if isinstance(info.get("parameters"), Mapping) else {}
    properties = params_spec.get("properties") if isinstance(params_spec.get("properties"), Mapping) else {}
    path_names = _PATH_PARAM.findall(path)
    parameters: list[dict[str, Any]] = []
    for name in path_names:
        spec = properties.get(name) if isinstance(properties.get(name), Mapping) else {"type": "string"}
        parameters.append({"name": name, "in": "path", "required": True, "schema": _schema(spec)})
    body_properties: dict[str, Any] = {}
    body_required: list[str] = []
    for raw_name, spec in properties.items():
        if raw_name in path_names or not isinstance(spec, Mapping):
            continue
        name, schema = _parameter_schema(raw_name, spec)
        required = not _flag(spec.get("optional"))
        if method in _BODY_METHODS:
            body_properties[name] = schema
            if required:
                body_required.append(name)
        else:
            parameters.append({"name": name, "in": "query", "required": required, "schema": schema})
    text = str(info.get("description") or "").strip()
    notes = [text] if text else []
    permissions = _permissions_text(info.get("permissions"))
    if permissions:
        notes.append(f"Permissions: {permissions}")
    if info.get("allowtoken") in (0, "0"):
        notes.append("API tokens cannot call this operation; it needs a ticket-based session.")
    operation: dict[str, Any] = {
        "operationId": _operation_id(method, path),
        "summary": _first_sentence(text) if text else f"{method} {path}",
        "description": "\n\n".join(notes),
        "tags": [_tag(path)],
        "parameters": parameters,
        "responses": {
            "200": {
                "description": "Success",
                "content": {"application/json": {"schema": {
                    "type": "object",
                    "properties": {"data": _schema(info["returns"]) if isinstance(info.get("returns"), Mapping) else {}},
                }}},
            }
        },
    }
    if info.get("name"):
        operation["x-apidoc-name"] = info["name"]
    if body_properties:
        body_schema: dict[str, Any] = {"type": "object", "properties": body_properties}
        if body_required:
            body_schema["required"] = body_required
        operation["requestBody"] = {
            "required": bool(body_required),
            "content": {"application/x-www-form-urlencoded": {"schema": body_schema}},
        }
    return operation


def apidoc_to_openapi(
    tree: Any,
    *,
    title: str = "API",
    version: str = "",
    description: str = "",
    server_url: str | None = None,
    security_schemes: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Convert an apidoc schema tree (parsed ``apidoc.js``) to OpenAPI 3.

    ``server_url`` becomes ``servers[0].url``; a relative prefix such as
    ``/api2/json`` is joined with the server's ``base_url`` at runtime.
    """
    if not is_apidoc_tree(tree):
        raise ValueError("Not an apidoc schema tree: expected a list of nodes with 'path'")
    paths: dict[str, dict[str, Any]] = {}
    tags: dict[str, str] = {}
    for node in _walk(tree):
        path = str(node["path"])
        info = node.get("info") if isinstance(node.get("info"), Mapping) else {}
        for method in _METHODS:
            definition = info.get(method)
            if not isinstance(definition, Mapping):
                continue
            paths.setdefault(path, {})[method.lower()] = _operation(path, method, definition)
            tag = _tag(path)
            tags.setdefault(tag, "")
            if method == "GET" and "/".join(_static_segments(path)) == tag and not tags[tag]:
                tags[tag] = _first_sentence(str(definition.get("description") or ""), 300)
    document: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": {"title": title, "version": version or "unknown"},
        "tags": [{"name": name, "description": text} for name, text in sorted(tags.items())],
        "paths": paths,
    }
    if description:
        document["info"]["description"] = description
    if server_url is not None:
        document["servers"] = [{"url": server_url}]
    if security_schemes:
        document["components"] = {"securitySchemes": dict(security_schemes)}
    return document
