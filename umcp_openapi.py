#!/usr/bin/env python3
"""Expose an HTTP API described by OpenAPI/Swagger as an MCP server.

``OpenAPIMCPServer`` (sync, built on :class:`umcp.MCPServer`) and
``AsyncOpenAPIMCPServer`` (built on :class:`aioumcp.AsyncMCPServer`) load an
API description at start-up and derive MCP tools and prompts from it. Nothing
is generated ahead of time and nothing is specific to one API: operations,
arguments, descriptions, search vocabulary and prompts all come from the
specification that is loaded.

Supported inputs:

* OpenAPI 3.0/3.1 and Swagger 2.0, as JSON or YAML (YAML needs the optional
  ``PyYAML`` package), from a file, an ``http(s)`` URL or a mapping. Local
  and relative external ``$ref`` pointers are resolved, so multi-file
  specifications work as published.
* Any other JSON/YAML format through a ``converter`` callable that returns
  OpenAPI 3 (see ``umcp_apidoc`` for the ``apidoc.js`` schema tree format).

Progressive disclosure is the default. ``tools/list`` starts with a few
discovery tools (``search_operations``, ``describe_operation``,
``call_operation``, ``expose_operations``, ``list_operation_tags``).
Describing or exposing an operation adds it to ``tools/list`` as a
first-class tool and emits ``notifications/tools/list_changed``. Set
``disclosure="all"`` to publish every operation up front.

Prompts are generated from the API definition: an overview prompt, one
prompt per tag and one prompt per operation. Operation prompts follow the
same disclosure rules as operation tools.

HTTP calls use ``urllib``; the module has no required third-party
dependencies.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import ssl
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from os import environ
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener, urlopen

from aioumcp import AsyncMCPServer
from umcp import MCPServer

__all__ = [
    "INDEXED_EXTENSION",
    "APIOperation",
    "APIParameter",
    "APIRequestBody",
    "APISpec",
    "ArgumentBinding",
    "AsyncOpenAPIMCPServer",
    "OpenAPIMCPServer",
    "load_api_document",
    "load_converter",
]

HTTP_METHODS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
DISCLOSURE_MODES = ("progressive", "all")
META_TOOL_NAMES = (
    "search_operations",
    "describe_operation",
    "call_operation",
    "expose_operations",
    "list_operation_tags",
)
_TOOL_NAME_MAX = 64
_JSON_TYPES = {"application/json", "text/json"}
_FORM_TYPE = "application/x-www-form-urlencoded"
_MULTIPART_TYPE = "multipart/form-data"
_USER_AGENT = "umcp-openapi/0.3.2"
# Schema extension for "indexed" parameter families: an object argument whose
# keys are indexes, sent as ``<name><index>=<value>`` (``{"0": v}`` -> ``net0=v``).
INDEXED_EXTENSION = "x-umcp-indexed"


# ---------------------------------------------------------------------------
# Document loading and $ref resolution
# ---------------------------------------------------------------------------


def _is_url(location: str) -> bool:
    return urlsplit(location).scheme in ("http", "https")


def _make_ssl_context(verify_tls: bool = True, ca_file: str | None = None) -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=ca_file)
    if not verify_tls:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def _read_location(
    location: str,
    *,
    ssl_context: ssl.SSLContext | None = None,
    timeout: float = 60.0,
    headers: Mapping[str, str] | None = None,
) -> str:
    if _is_url(location):
        request = Request(location, headers={"User-Agent": _USER_AGENT, **dict(headers or {})})
        with urlopen(request, timeout=timeout, context=ssl_context) as response:  # noqa: S310 - operator supplied
            return response.read().decode("utf-8")
    return Path(location).read_text(encoding="utf-8")


_JS_ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+[A-Za-z_$][\w$]*\s*=\s*")


def _parse_document_text(text: str, location: str = "<memory>") -> Any:
    """Parse JSON, YAML, or JSON assigned to a JavaScript variable.

    The last form (``const schema = [...];``) is how some API viewers ship
    their schema; only the JSON literal is read, nothing is executed.
    """
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        return json.loads(text)
    assignment = _JS_ASSIGNMENT.match(text)
    if assignment:
        data, _end = json.JSONDecoder().raw_decode(text, assignment.end())
        return data
    try:
        import yaml  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise ValueError(
            f"{location} looks like YAML; install PyYAML (pip install 'umcp[yaml]') "
            "or provide the specification as JSON"
        ) from exc
    return _stringify_keys(yaml.safe_load(text))


def _stringify_keys(value: Any) -> Any:
    """YAML may load status codes as ints; JSON pointers need string keys."""
    if isinstance(value, dict):
        return {str(key): _stringify_keys(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_stringify_keys(item) for item in value]
    return value


def _join_location(base: str, ref: str) -> str:
    if not ref:
        return base
    if _is_url(ref) or ref.startswith("/") and not _is_url(base):
        return ref
    if _is_url(base):
        return urljoin(base, ref)
    return str((Path(base).parent / ref).resolve())


def _unescape_pointer_token(token: str) -> str:
    return unquote(token).replace("~1", "/").replace("~0", "~")


class _RefResolver:
    """Inline ``$ref`` pointers across one or more documents.

    Resolution is memoised per ``(document, pointer)`` and cycles are replaced
    by a small placeholder schema so recursive types cannot loop forever.
    Resolved values share structure; callers must treat them as read-only.
    """

    def __init__(self, root: Any, location: str, loader: Callable[[str], Any]):
        self._documents: dict[str, Any] = {location: root}
        self._loader = loader
        self._memo: dict[tuple[str, str], Any] = {}
        self._active: set[tuple[str, str]] = set()
        self.root_location = location

    def _document(self, location: str) -> Any:
        if location not in self._documents:
            self._documents[location] = self._loader(location)
        return self._documents[location]

    def _lookup(self, location: str, pointer: str) -> Any:
        node = self._document(location)
        if not pointer or pointer == "/":
            return node
        for token in pointer.lstrip("/").split("/"):
            token = _unescape_pointer_token(token)
            if isinstance(node, list):
                node = node[int(token)]
            elif isinstance(node, dict) and token in node:
                node = node[token]
            else:
                raise ValueError(f"Unresolvable $ref #{pointer} in {location}")
        return node

    def resolve(self, node: Any, location: str | None = None) -> Any:
        return self._resolve(node, location or self.root_location)

    def _resolve(self, node: Any, location: str) -> Any:
        if isinstance(node, list):
            return [self._resolve(item, location) for item in node]
        if not isinstance(node, dict):
            return node
        ref = node.get("$ref")
        if isinstance(ref, str):
            target_part, _, pointer = ref.partition("#")
            target = _join_location(location, target_part) if target_part else location
            key = (target, pointer)
            siblings = {k: v for k, v in node.items() if k != "$ref"}
            if key in self._active:
                name = pointer.rsplit("/", 1)[-1] or ref
                resolved: Any = {"type": "object", "description": f"Recursive reference to {name}"}
            elif key in self._memo:
                resolved = self._memo[key]
            else:
                self._active.add(key)
                try:
                    resolved = self._resolve(self._lookup(target, pointer), target)
                finally:
                    self._active.discard(key)
                self._memo[key] = resolved
            if siblings and isinstance(resolved, dict):
                merged = dict(resolved)
                merged.update(self._resolve(siblings, location))
                return merged
            return resolved
        return {key: self._resolve(value, location) for key, value in node.items()}


SpecConverter = Callable[[Any], Mapping[str, Any]]
"""Converts a parsed non-OpenAPI document (JSON/YAML/JS literal) to OpenAPI 3."""


def load_api_document(
    source: str | Path | Mapping[str, Any] | list[Any],
    *,
    converter: SpecConverter | None = None,
    verify_tls: bool = True,
    ca_file: str | None = None,
    timeout: float = 60.0,
    headers: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], str, _RefResolver]:
    """Load an API description and return ``(document, location, resolver)``.

    ``source`` may be a file path, an ``http(s)`` URL or an already parsed
    mapping. OpenAPI 3.x and Swagger 2.0 are used as-is. Any other document
    is passed to ``converter`` (for example :func:`umcp_apidoc.apidoc_to_openapi`),
    which must return an OpenAPI 3 document.
    """
    context = _make_ssl_context(verify_tls, ca_file)

    def loader(location: str) -> Any:
        text = _read_location(location, ssl_context=context, timeout=timeout, headers=headers)
        return _parse_document_text(text, location)

    if isinstance(source, Mapping):
        location = "memory://spec"
        document: Any = dict(source)
    elif isinstance(source, list):
        location = "memory://spec"
        document = list(source)
    else:
        location = str(source)
        if not _is_url(location):
            location = str(Path(location).expanduser().resolve())
        document = loader(location)
    if not (isinstance(document, dict) and ("openapi" in document or "swagger" in document)):
        if converter is None:
            raise ValueError(
                "API description is neither OpenAPI 3 nor Swagger 2; pass a converter for this format"
            )
        document = dict(converter(document))
    if "openapi" not in document and "swagger" not in document:
        raise ValueError("Converter did not return an OpenAPI 3 or Swagger 2 document")
    return document, location, _RefResolver(document, location, loader)


def load_converter(reference: str) -> SpecConverter:
    """Import a converter from ``"module:function"`` (used by the CLI)."""
    from importlib import import_module

    module_name, sep, attr = reference.partition(":")
    if not sep or not module_name or not attr:
        raise ValueError("converter must be given as module:function")
    converter = getattr(import_module(module_name), attr)
    if not callable(converter):
        raise ValueError(f"{reference} is not callable")
    return converter


def _static_segments(path: str) -> list[str]:
    return [segment for segment in path.strip("/").split("/") if segment and not segment.startswith("{")]


# ---------------------------------------------------------------------------
# Normalised operation model
# ---------------------------------------------------------------------------


@dataclass
class APIParameter:
    name: str
    location: str  # path | query | header | cookie
    required: bool
    schema: dict[str, Any]
    description: str = ""
    explode: bool = True


@dataclass
class APIRequestBody:
    content_type: str
    schema: dict[str, Any]
    required: bool
    description: str = ""
    flattened: bool = False  # body properties are top-level tool arguments


@dataclass(frozen=True)
class ArgumentBinding:
    """Where a tool argument goes in the HTTP request."""

    location: str  # path | query | header | cookie | body | body_property
    wire: str  # parameter/property name on the wire (content type for ``body``)
    indexed: bool = False  # INDEXED_EXTENSION family: {"0": v} -> <wire>0=v
    explode: bool = True  # arrays in query strings: repeat the key or join with commas


@dataclass
class APIOperation:
    name: str
    operation_id: str
    method: str
    path: str
    summary: str
    description: str
    tags: list[str]
    parameters: list[APIParameter]
    body: APIRequestBody | None
    responses: dict[str, Any]
    deprecated: bool = False
    arguments: dict[str, ArgumentBinding] = field(default_factory=dict)
    input_schema: dict[str, Any] = field(default_factory=dict)
    extensions: dict[str, Any] = field(default_factory=dict)
    # field -> stemmed search terms; built once by APISpec.
    search_terms: dict[str, frozenset[str]] = field(default_factory=dict)
    search_words: dict[str, tuple[str, ...]] = field(default_factory=dict)
    path_terms: frozenset[str] = frozenset()

    @property
    def read_only(self) -> bool:
        return self.method in READ_METHODS

    @property
    def required_arguments(self) -> list[str]:
        return list(self.input_schema.get("required", []))

    def annotations(self) -> dict[str, Any]:
        title = self.summary or f"{self.method} {self.path}"
        return {
            "title": title[:120],
            "readOnlyHint": self.read_only,
            "destructiveHint": self.method == "DELETE",
            "idempotentHint": self.method in READ_METHODS | {"PUT", "DELETE"},
            "openWorldHint": True,
        }


def _sanitize_name(raw: str) -> str:
    name = re.sub(r"[^A-Za-z0-9_]+", "_", raw).strip("_")
    name = re.sub(r"_+", "_", name)
    if not name:
        name = "operation"
    if name[0].isdigit():
        name = f"op_{name}"
    return name[:_TOOL_NAME_MAX]


def _safe_arg_name(raw: str, taken: Mapping[str, Any]) -> str:
    """Return a client-safe JSON property name (``^[A-Za-z0-9_.-]{1,64}$``)."""
    name = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("_") or "arg"
    name = name[:_TOOL_NAME_MAX]
    if name not in taken:
        return name
    counter = 2
    while f"{name[:60]}_{counter}" in taken:
        counter += 1
    return f"{name[:60]}_{counter}"


def _split_words(text: str) -> list[str]:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return [w for w in re.split(r"[^A-Za-z0-9]+", text.lower()) if w]


def _stem(word: str) -> str:
    """Tiny plural stemmer: ``nodes`` -> ``node``, ``policies`` -> ``policy``."""
    if len(word) <= 3 or word.endswith(("ss", "us", "is")):
        return word
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith(("sses", "xes", "zes", "ches", "shes", "uses")):
        return word[:-2]
    if word.endswith("s"):
        return word[:-1]
    return word


def _pick_content_type(content: Mapping[str, Any]) -> str | None:
    types = list(content)
    if not types:
        return None
    lowered = {t.split(";")[0].strip().lower(): t for t in types}
    for preferred in ("application/json", "text/json"):
        if preferred in lowered:
            return lowered[preferred]
    for t_lower, original in lowered.items():
        if t_lower.endswith("+json"):
            return original
    for preferred in (_FORM_TYPE, _MULTIPART_TYPE, "text/plain"):
        if preferred in lowered:
            return lowered[preferred]
    return types[0]


def _schema_is_object_with_properties(schema: Any) -> bool:
    return isinstance(schema, dict) and isinstance(schema.get("properties"), dict) and bool(schema["properties"]) and (
        schema.get("type") in (None, "object")
    )


_SCHEMA_MAP_KEYS = ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas")
_SCHEMA_ONE_KEYS = ("items", "additionalProperties", "not", "propertyNames", "contains", "if", "then", "else")
_SCHEMA_LIST_KEYS = ("allOf", "anyOf", "oneOf", "prefixItems")
_OPENAPI_ONLY_KEYS = frozenset({"example", "xml", "externalDocs", "discriminator", "collectionFormat"})


def _prune_schema(schema: Any, depth: int, max_depth: int) -> Any:
    """Return a copy of ``schema`` with nesting limited to ``max_depth``."""
    if not isinstance(schema, dict):
        return schema
    if depth >= max_depth and ("properties" in schema or "items" in schema or "allOf" in schema):
        pruned: dict[str, Any] = {k: schema[k] for k in ("type", "description", "title") if k in schema}
        pruned.setdefault("type", "object")
        note = "Nested structure omitted; see describe_operation or the API documentation."
        pruned["description"] = f"{pruned.get('description', '')} ({note})".strip()
        return pruned
    result: dict[str, Any] = {}
    for key, value in schema.items():
        if key in _SCHEMA_MAP_KEYS and isinstance(value, dict):
            result[key] = {k: _prune_schema(v, depth + 1, max_depth) for k, v in value.items()}
        elif key in _SCHEMA_ONE_KEYS and isinstance(value, dict):
            result[key] = _prune_schema(value, depth + 1, max_depth)
        elif key in _SCHEMA_LIST_KEYS and isinstance(value, list):
            result[key] = [_prune_schema(v, depth + 1, max_depth) for v in value]
        else:
            result[key] = value
    return result


def _public_schema(schema: Any, *, direction: str = "input") -> Any:
    """Copy ``schema`` without vendor extensions and OpenAPI-only keywords.

    For request (``input``) schemas, ``readOnly`` properties are removed; for
    response (``output``) schemas, ``writeOnly`` properties are removed.
    """
    if isinstance(schema, list):
        return [_public_schema(item, direction=direction) for item in schema]
    if not isinstance(schema, dict):
        return schema
    hidden = "readOnly" if direction == "input" else "writeOnly"
    result: dict[str, Any] = {}
    for key, value in schema.items():
        if key.startswith("x-") or key in _OPENAPI_ONLY_KEYS:
            continue
        if key in _SCHEMA_MAP_KEYS and isinstance(value, dict):
            kept = {
                k: _public_schema(v, direction=direction)
                for k, v in value.items()
                if not (key == "properties" and isinstance(v, dict) and v.get(hidden) is True)
            }
            result[key] = kept
            if key == "properties" and isinstance(schema.get("required"), list):
                result["required"] = [r for r in schema["required"] if r in kept]
        elif key == "required" and "properties" in schema:
            result.setdefault("required", value)
        elif key in _SCHEMA_ONE_KEYS and isinstance(value, dict):
            result[key] = _public_schema(value, direction=direction)
        elif key in _SCHEMA_LIST_KEYS and isinstance(value, list):
            result[key] = [_public_schema(v, direction=direction) for v in value]
        else:
            result[key] = value
    if result.get("required") == []:
        del result["required"]
    return result


def _normalise_nullable(schema: Any) -> Any:
    """Convert OpenAPI 3.0 ``nullable`` markers into JSON Schema types."""
    if isinstance(schema, list):
        return [_normalise_nullable(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    result = {k: _normalise_nullable(v) for k, v in schema.items() if k != "nullable"}
    if schema.get("nullable") is True and isinstance(result.get("type"), str):
        result["type"] = [result["type"], "null"]
    return result


# Field weights for search. Names and summaries dominate; descriptions only
# break ties. "context" holds vocabulary inherited from the spec itself: the
# summaries of operations on ancestor paths and the descriptions of the
# operation's tags. "initials" holds initialisms of adjacent words in the
# summary and context ("virtual machine" -> "vm"), so abbreviations used by
# callers match the API's own wording without a hand-written synonym list.
_SEARCH_WEIGHTS = {
    "name": 4.0, "summary": 3.0, "path": 2.5, "tags": 2.0, "initials": 2.0, "context": 1.25, "description": 0.75,
}
_VERB_METHODS = {
    "list": {"GET"}, "get": {"GET"}, "show": {"GET"}, "read": {"GET"}, "fetch": {"GET"},
    "inspect": {"GET"}, "find": {"GET"}, "status": {"GET"},
    "create": {"POST"}, "add": {"POST"}, "new": {"POST"}, "deploy": {"POST"},
    "update": {"PUT", "PATCH", "POST"}, "set": {"PUT", "POST"}, "change": {"PUT", "PATCH"},
    "modify": {"PUT", "PATCH"}, "edit": {"PUT", "PATCH"},
    "delete": {"DELETE"}, "remove": {"DELETE"}, "destroy": {"DELETE"},
}
_STOP_WORDS = frozenset({"a", "an", "the", "of", "for", "to", "in", "on", "and", "or", "with", "by", "my", "all"})


class APISpec:
    """Normalised view of an OpenAPI/Swagger document."""

    def __init__(
        self,
        source: str | Path | Mapping[str, Any] | list[Any],
        *,
        converter: SpecConverter | None = None,
        verify_tls: bool = True,
        ca_file: str | None = None,
        timeout: float = 60.0,
        fetch_headers: Mapping[str, str] | None = None,
        reserved_names: Iterable[str] = META_TOOL_NAMES,
        max_schema_depth: int = 6,
        max_flatten_properties: int = 150,
    ):
        self.document, self.location, resolver = load_api_document(
            source, converter=converter, verify_tls=verify_tls, ca_file=ca_file, timeout=timeout,
            headers=fetch_headers,
        )
        self.max_schema_depth = max_schema_depth
        self.max_flatten_properties = max_flatten_properties
        info = self.document.get("info") or {}
        self.title = str(info.get("title") or "API")
        self.version = str(info.get("version") or "")
        self.description = str(info.get("description") or "")
        self.is_swagger2 = str(self.document.get("swagger", "")).startswith("2")
        self.tags: dict[str, str] = {}
        for tag in resolver.resolve(self.document.get("tags") or []):
            if isinstance(tag, dict) and tag.get("name"):
                self.tags[str(tag["name"])] = str(tag.get("description") or tag.get("x-displayName") or "")
        self.security_schemes = resolver.resolve(
            (self.document.get("components") or {}).get("securitySchemes")
            or self.document.get("securityDefinitions")
            or {}
        )
        self.server_url = self._server_url()
        self.operations: dict[str, APIOperation] = {}
        self._reserved = set(reserved_names)
        self._idf_key: tuple[int, int] | None = None
        self._idf: dict[str, float] = {}
        self._search_cache: OrderedDict[tuple[Any, ...], tuple[tuple[float, APIOperation], ...]] = OrderedDict()
        self._build_operations(resolver)

    # -- servers -----------------------------------------------------------

    def _server_url(self) -> str:
        doc = self.document
        if self.is_swagger2:
            host = doc.get("host")
            base_path = doc.get("basePath") or ""
            if host:
                scheme = (doc.get("schemes") or ["https"])[0]
                return f"{scheme}://{host}{base_path}"
            url = base_path
        else:
            servers = doc.get("servers") or []
            url = ""
            if servers and isinstance(servers[0], dict):
                url = str(servers[0].get("url") or "")
                for var, spec in (servers[0].get("variables") or {}).items():
                    url = url.replace("{" + var + "}", str((spec or {}).get("default", "")))
        if url and not _is_url(url) and _is_url(self.location):
            return urljoin(self.location, url)
        return url

    # -- operations --------------------------------------------------------

    def _build_operations(self, resolver: _RefResolver) -> None:
        paths = self.document.get("paths") or {}
        global_consumes = self.document.get("consumes") or ["application/json"]
        for path, raw_item in paths.items():
            item = resolver.resolve(raw_item)
            if not isinstance(item, dict):
                continue
            common = item.get("parameters") or []
            for method in HTTP_METHODS:
                op = item.get(method)
                if not isinstance(op, dict):
                    continue
                self._add_operation(path, method.upper(), op, common, global_consumes)
        self._index_operations()

    def _unique_name(self, candidate: str, method: str, path: str) -> str:
        name = _sanitize_name(candidate)
        if name in self._reserved:
            name = f"{name}_op"
        if name not in self.operations:
            return name
        alt = _sanitize_name(f"{method.lower()}_{path}")
        if alt not in self.operations and alt not in self._reserved:
            return alt
        counter = 2
        while f"{name[: _TOOL_NAME_MAX - 4]}_{counter}" in self.operations:
            counter += 1
        return f"{name[: _TOOL_NAME_MAX - 4]}_{counter}"

    def _add_operation(
        self, path: str, method: str, op: dict[str, Any], common: list[Any], global_consumes: list[str]
    ) -> None:
        merged: dict[tuple[str, str], dict[str, Any]] = {}
        for param in [*common, *(op.get("parameters") or [])]:
            if isinstance(param, dict) and param.get("name") and param.get("in"):
                merged[(param["name"], param["in"])] = param

        parameters: list[APIParameter] = []
        body: APIRequestBody | None = None
        form_fields: dict[str, Any] = {}
        form_required: list[str] = []
        has_file = False
        for (name, location), param in merged.items():
            if location == "body":  # Swagger 2
                consumes = op.get("consumes") or global_consumes
                body = APIRequestBody(
                    content_type=_pick_content_type({c: None for c in consumes}) or "application/json",
                    schema=_normalise_nullable(param.get("schema") or {}),
                    required=bool(param.get("required")),
                    description=str(param.get("description") or ""),
                )
                continue
            schema = param.get("schema")
            if schema is None:  # Swagger 2 inline parameter schema
                schema = {k: v for k, v in param.items() if k in (
                    "type", "format", "items", "enum", "default", "minimum", "maximum",
                    "minLength", "maxLength", "pattern", "collectionFormat",
                )}
            schema = _normalise_nullable(dict(schema))
            description = str(param.get("description") or schema.get("description") or "")
            if description and "description" not in schema:
                schema["description"] = description
            if location == "formData":  # Swagger 2
                if schema.get("type") == "file":
                    schema = {"type": "string", "format": "binary", "description": description}
                    has_file = True
                form_fields[name] = schema
                if param.get("required"):
                    form_required.append(name)
                continue
            if location not in ("path", "query", "header", "cookie"):
                continue
            if location == "header" and name.lower() in ("accept", "content-type", "authorization"):
                continue  # OpenAPI: these are controlled by the client, not by parameters
            explode = param.get("explode", param.get("style", "form") == "form" and location in ("query", "cookie"))
            if schema.get("collectionFormat") in ("csv", "ssv", "tsv", "pipes"):
                explode = False
            elif schema.get("collectionFormat") == "multi":
                explode = True
            parameters.append(APIParameter(
                name=name,
                location=location,
                required=bool(param.get("required")) or location == "path",
                schema=schema,
                description=description,
                explode=bool(explode),
            ))
        if form_fields:
            consumes = op.get("consumes") or global_consumes
            content_type = _MULTIPART_TYPE if has_file or _MULTIPART_TYPE in consumes else _FORM_TYPE
            schema = {"type": "object", "properties": form_fields}
            if form_required:
                schema["required"] = form_required
            body = APIRequestBody(content_type=content_type, schema=schema, required=bool(form_required))
        request_body = op.get("requestBody")
        if isinstance(request_body, dict):
            content = request_body.get("content") or {}
            content_type = _pick_content_type(content)
            if content_type:
                media = content.get(content_type) or {}
                body = APIRequestBody(
                    content_type=content_type,
                    schema=_normalise_nullable(media.get("schema") or {}),
                    required=bool(request_body.get("required")),
                    description=str(request_body.get("description") or ""),
                )

        operation_id = str(op.get("operationId") or f"{method.lower()}_{path}")
        name = self._unique_name(operation_id, method, path)
        tags = [str(t) for t in (op.get("tags") or [])] or [_default_tag(path)]
        for tag in tags:
            self.tags.setdefault(tag, "")
        summary = " ".join(str(op.get("summary") or "").split())
        description = str(op.get("description") or "").strip()
        if not summary:
            summary = description.split("\n", 1)[0][:200] if description else f"{method} {path}"
        operation = APIOperation(
            name=name,
            operation_id=operation_id,
            method=method,
            path=path,
            summary=summary,
            description=description,
            tags=tags,
            parameters=parameters,
            body=body,
            responses=op.get("responses") or {},
            deprecated=bool(op.get("deprecated")),
            extensions={k: v for k, v in op.items() if k.startswith("x-")},
        )
        self._build_arguments(operation)
        self.operations[name] = operation

    def _build_arguments(self, op: APIOperation) -> None:
        """Derive the tool ``inputSchema`` and argument bindings for ``op``.

        Path, query, header and cookie parameters become arguments. An object
        request body with named properties (and no free-form extras) is
        flattened into top-level arguments; any other body is one ``body``
        argument. Argument names are made client-safe and unique; the binding
        keeps the original wire name.
        """
        properties: dict[str, Any] = {}
        required: list[str] = []
        bindings: dict[str, ArgumentBinding] = {}
        depth = self.max_schema_depth

        def add(candidates: Iterable[str], location: str, wire: str, raw_schema: Any,
                is_required: bool, explode: bool = True) -> None:
            options = list(candidates)
            preferred = _safe_arg_name(options[0], {})
            if preferred not in bindings:
                arg = preferred
            else:
                # Keep the original-name + location spelling for genuine
                # collisions between parameters in different locations.
                alternative = next((_safe_arg_name(c, {}) for c in options[1:]
                                    if _safe_arg_name(c, {}) not in bindings), None)
                arg = alternative or _safe_arg_name(preferred, bindings)
            pruned = _prune_schema(raw_schema if isinstance(raw_schema, dict) else {}, 1, depth)
            indexed = bool(pruned.get(INDEXED_EXTENSION)) and location not in ("path", "body")
            bindings[arg] = ArgumentBinding(location, wire, indexed, explode)
            public = _public_schema(pruned)
            if arg != wire and location != "body":
                public["description"] = f"{public.get('description', '')} (sent as '{wire}')".strip()
            properties[arg] = public
            if is_required:
                required.append(arg)

        for param in op.parameters:
            schema = dict(param.schema)
            schema.setdefault("description", f"{param.location} parameter")
            if param.location in ("header", "cookie"):
                schema["description"] = f"[{param.location}] {schema['description']}"
            add([param.name, f"{param.name}_{param.location}"], param.location, param.name, schema,
                param.required, param.explode)
        body = op.body
        if body is not None:
            schema = body.schema if isinstance(body.schema, dict) else {}
            public_props = _public_schema(schema).get("properties", {})
            extras = schema.get("additionalProperties")
            flatten = (
                _schema_is_object_with_properties(schema)
                and not schema.get("oneOf") and not schema.get("anyOf")
                and bool(public_props)
                and extras in (None, False)
                and len(public_props) <= self.max_flatten_properties
            )
            if flatten:
                body.flattened = True
                body_required = set(schema.get("required") or [])
                for prop_name in public_props:
                    add([prop_name, f"{prop_name}_body"], "body_property", prop_name,
                        schema["properties"][prop_name], body.required and prop_name in body_required)
            else:
                desc = body.description or f"Request body ({body.content_type})"
                body_schema = dict(schema)
                body_schema["description"] = f"{desc}. {body_schema.get('description', '')}".strip(" .") + "."
                add(["body", "request_body"], "body", body.content_type, body_schema, body.required)
        input_schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
        if required:
            input_schema["required"] = required
        op.arguments = bindings
        op.input_schema = input_schema

    # -- search ------------------------------------------------------------

    def _index_operations(self) -> None:
        """Build search terms for every operation from the specification text."""
        # Summaries of the operations on each path, preferring GET (collection
        # and item reads usually describe what lives at a path).
        path_summaries: dict[str, str] = {}
        for op in sorted(self.operations.values(), key=lambda o: o.method != "GET"):
            path_summaries.setdefault(op.path.rstrip("/"), op.summary)
        for op in self.operations.values():
            context_text: list[str] = []
            segments = op.path.strip("/").split("/")
            for end in range(1, len(segments)):
                ancestor = "/" + "/".join(segments[:end])
                if ancestor in path_summaries:
                    context_text.append(path_summaries[ancestor])
            context_text.extend(self.tags.get(tag, "")[:300] for tag in op.tags)
            fields = {
                "name": _split_words(op.name) + _split_words(op.operation_id),
                "summary": _split_words(op.summary),
                "tags": [w for t in op.tags for w in _split_words(t)],
                "path": _split_words(op.path),
                "context": [w for text in context_text for w in _split_words(text)],
                "description": _split_words(op.description[:600]),
            }
            initials: list[str] = []
            for text in (op.summary, *context_text):
                words = [w for w in _split_words(text) if w not in _STOP_WORDS and not w.isdigit()]
                initials.extend(a[0] + b[0] for a, b in zip(words, words[1:], strict=False))
            fields["initials"] = initials
            op.search_words = {k: tuple(dict.fromkeys(v)) for k, v in fields.items()}
            op.search_terms = {k: frozenset(_stem(w) for w in v) for k, v in fields.items()}
            op.path_terms = frozenset(_stem(w) for s in _static_segments(op.path) for w in _split_words(s)) - _STOP_WORDS

    def clear_search_cache(self) -> None:
        """Discard ranking results after operation filtering or mutation."""
        self._search_cache.clear()
        self._idf_key = None

    def _inverse_document_frequency(self) -> dict[str, float]:
        key = (id(self.operations), len(self.operations))
        if self._idf_key != key:
            counts: dict[str, int] = {}
            for op in self.operations.values():
                for term in frozenset().union(*op.search_terms.values()):
                    counts[term] = counts.get(term, 0) + 1
            total = max(len(self.operations), 1)
            self._idf = {t: math.log(1 + (total - n + 0.5) / (n + 0.5)) for t, n in counts.items()}
            self._idf_key = key
        return self._idf

    def search(
        self,
        query: str = "",
        *,
        tag: str | None = None,
        method: str | None = None,
        names: Iterable[str] | None = None,
    ) -> list[tuple[float, APIOperation]]:
        """Rank operations for ``query``.

        Scoring is a field-weighted IDF match over names, summaries, tags,
        paths, inherited context and descriptions, with light stemming,
        initialisms taken from the API's own wording, HTTP verb hints
        (``list`` -> GET) and a bonus for operations whose path is fully
        described by the query. Everything is derived from the loaded
        specification.
        """
        name_filter = tuple(dict.fromkeys(names)) if names is not None else None
        cache_key = (query, tag, method, name_filter)
        cached = self._search_cache.get(cache_key)
        if cached is not None:
            self._search_cache.move_to_end(cache_key)
            return list(cached)
        candidates = [self.operations[n] for n in name_filter] if name_filter is not None else list(self.operations.values())
        if tag:
            tag_l = tag.lower()
            candidates = [op for op in candidates if any(t.lower() == tag_l for t in op.tags)]
        if method:
            method_u = method.upper()
            candidates = [op for op in candidates if op.method == method_u]
        words = [w for w in _split_words(query) if w not in _STOP_WORDS] or _split_words(query)
        if not words:
            results = [(0.0, op) for op in sorted(candidates, key=lambda o: (o.tags[0], o.path, o.method))]
            return self._cache_search(cache_key, results)
        terms = [_stem(w) for w in words]
        query_terms = set(terms)
        idf = self._inverse_document_frequency()
        default_idf = math.log(1 + len(self.operations) + 0.5)
        query_l = query.strip().lower()
        scored: list[tuple[float, APIOperation]] = []
        for op in candidates:
            score = 0.0
            matched = 0
            for term, word in zip(terms, words, strict=True):
                best = 0.0
                verb = _VERB_METHODS.get(word)
                # A verb ("list", "delete") mostly states intent, which the
                # method hint below covers; it is weak evidence as content.
                weight_idf = idf.get(term, default_idf) * (0.35 if verb is not None and len(words) > 1 else 1.0)
                for field_name, weight in _SEARCH_WEIGHTS.items():
                    if term in op.search_terms[field_name]:
                        best = max(best, weight * weight_idf)
                    elif len(word) >= 4 and any(word in w for w in op.search_words[field_name]):
                        best = max(best, 0.3 * weight * weight_idf)
                if verb is not None and op.method in verb:
                    best = max(best, 1.0) + 0.5
                if best:
                    matched += 1
                score += best
            if not score:
                continue
            score *= (matched / len(terms)) ** 2
            if op.path_terms:
                coverage = len(op.path_terms & query_terms) / len(op.path_terms)
                score *= 1.0 + coverage
            if query_l in (op.name.lower(), op.operation_id.lower()):
                score += 100.0
            if op.deprecated:
                score *= 0.5
            scored.append((score, op))
        scored.sort(key=lambda item: (-item[0], len(item[1].path), item[1].name))
        return self._cache_search(cache_key, scored)

    def _cache_search(
        self,
        key: tuple[Any, ...],
        results: list[tuple[float, APIOperation]],
    ) -> list[tuple[float, APIOperation]]:
        frozen = tuple(results)
        self._search_cache[key] = frozen
        self._search_cache.move_to_end(key)
        while len(self._search_cache) > 128:
            self._search_cache.popitem(last=False)
        return list(frozen)


def _default_tag(path: str) -> str:
    static = _static_segments(path)
    return static[0] if static else "default"


# ---------------------------------------------------------------------------
# Server mixin
# ---------------------------------------------------------------------------


class _SameOriginRedirectHandler(HTTPRedirectHandler):
    """Follow redirects only for safe methods on the same scheme, host and port.

    ``urllib`` copies every request header, including credentials, to the
    redirect target. Cross-origin and non-GET redirects are returned to the
    caller as 3xx responses instead.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        old, new = urlsplit(req.full_url), urlsplit(urljoin(req.full_url, newurl))
        if (old.scheme, old.hostname, old.port) != (new.scheme, new.hostname, new.port):
            return None
        if req.get_method() not in ("GET", "HEAD"):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@dataclass
class _PreparedRequest:
    method: str
    url: str
    headers: dict[str, str]
    body: bytes | None


@dataclass
class _APIResponse:
    status: int
    reason: str
    content_type: str
    body: bytes
    truncated: bool
    error: str | None = None


class _OpenAPIServerMixin:
    """Behaviour shared by the sync and async OpenAPI servers."""

    disclosure_modes = DISCLOSURE_MODES

    def _init_openapi(
        self,
        spec: str | Path | Mapping[str, Any] | list[Any] | APISpec,
        *,
        converter: SpecConverter | None = None,
        base_url: str | None = None,
        headers: Mapping[str, str] | None = None,
        query_params: Mapping[str, str] | None = None,
        disclosure: str = "progressive",
        read_only: bool = False,
        include_tags: Iterable[str] | None = None,
        exclude_tags: Iterable[str] | None = None,
        include_operations: Iterable[str] | None = None,
        exclude_operations: Iterable[str] | None = None,
        operation_filter: Callable[[APIOperation], bool] | None = None,
        max_exposed_tools: int = 32,
        auto_expose: bool = True,
        generate_prompts: bool = True,
        timeout: float = 30.0,
        verify_tls: bool = True,
        ca_file: str | None = None,
        spec_headers: Mapping[str, str] | None = None,
        max_response_bytes: int = 2 * 1024 * 1024,
        max_result_chars: int = 60_000,
        server_name: str | None = None,
    ) -> None:
        if disclosure not in DISCLOSURE_MODES:
            raise ValueError(f"disclosure must be one of {DISCLOSURE_MODES}")
        if max_exposed_tools < 1:
            raise ValueError("max_exposed_tools must be positive")
        reserved = set(META_TOOL_NAMES)
        reserved.update(name[5:] for name in dir(self) if name.startswith("tool_") and callable(getattr(self, name)))
        self.api = spec if isinstance(spec, APISpec) else APISpec(
            spec,
            converter=converter,
            verify_tls=verify_tls,
            ca_file=ca_file,
            fetch_headers=spec_headers,
            reserved_names=reserved,
        )
        self.disclosure = disclosure
        self.read_only = read_only
        self.auto_expose = auto_expose
        self.generate_prompts = generate_prompts
        self.max_exposed_tools = max_exposed_tools
        self.request_timeout = timeout
        self.max_response_bytes = max_response_bytes
        self.max_result_chars = max_result_chars
        self.api_headers = dict(headers or {})
        self.api_query_params = dict(query_params or {})
        self.server_name = server_name
        self._ssl_context = _make_ssl_context(verify_tls, ca_file)
        self._opener = build_opener(HTTPSHandler(context=self._ssl_context), _SameOriginRedirectHandler())
        self.base_url = self._resolve_base_url(base_url).rstrip("/")
        parsed_base = urlsplit(self.base_url)
        if (parsed_base.scheme not in ("http", "https") or not parsed_base.hostname
                or parsed_base.query or parsed_base.fragment):
            raise ValueError(f"base_url must be an absolute http(s) URL without a query or fragment, got {self.base_url!r}")
        self._exposed: OrderedDict[str, None] = OrderedDict()
        self._lean_schemas: dict[str, dict[str, Any]] = {}
        self._filter_operations(
            read_only=read_only,
            include_tags=include_tags,
            exclude_tags=exclude_tags,
            include_operations=include_operations,
            exclude_operations=exclude_operations,
            operation_filter=operation_filter,
        )
        self._tag_prompt_names: dict[str, str] = {}
        for tag in self._active_tags():
            base = self._tag_prompt_name(tag)
            prompt_name = base
            counter = 2
            while prompt_name in self._tag_prompt_names:
                prompt_name = f"{base}_{counter}"
                counter += 1
            self._tag_prompt_names[prompt_name] = tag
        self._register_meta_tools()

    # -- configuration helpers ---------------------------------------------

    def _resolve_base_url(self, override: str | None) -> str:
        spec_url = self.api.server_url
        if not override:
            if not _is_url(spec_url):
                raise ValueError(
                    "The API description has no absolute server URL; pass base_url (for example https://host:port)"
                )
            return spec_url.rstrip("/")
        override = override.rstrip("/")
        parts = urlsplit(override)
        if parts.path in ("", "/") and spec_url and not _is_url(spec_url):
            return override + "/" + spec_url.strip("/") if spec_url.strip("/") else override
        if parts.path in ("", "/") and _is_url(spec_url):
            spec_path = urlsplit(spec_url).path.rstrip("/")
            return override + spec_path
        return override

    def _filter_operations(
        self,
        *,
        read_only: bool,
        include_tags: Iterable[str] | None,
        exclude_tags: Iterable[str] | None,
        include_operations: Iterable[str] | None,
        exclude_operations: Iterable[str] | None,
        operation_filter: Callable[[APIOperation], bool] | None,
    ) -> None:
        include_t = {t.lower() for t in include_tags} if include_tags else None
        exclude_t = {t.lower() for t in exclude_tags or ()}
        include_o = set(include_operations) if include_operations else None
        exclude_o = set(exclude_operations or ())
        kept: dict[str, APIOperation] = {}
        for name, op in self.api.operations.items():
            tags = {t.lower() for t in op.tags}
            ids = {name, op.operation_id}
            if read_only and not op.read_only:
                continue
            if include_t is not None and not tags & include_t:
                continue
            if tags & exclude_t:
                continue
            if include_o is not None and not ids & include_o:
                continue
            if ids & exclude_o:
                continue
            if operation_filter is not None and not operation_filter(op):
                continue
            kept[name] = op
        self.api.operations = kept
        self.api.clear_search_cache()

    def _active_tags(self) -> list[str]:
        seen: dict[str, None] = {}
        for op in self.api.operations.values():
            for tag in op.tags:
                seen.setdefault(tag, None)
        return sorted(seen)

    # -- MCP metadata --------------------------------------------------------

    def get_config(self) -> dict[str, Any]:
        config = super().get_config()  # type: ignore[misc]
        config["serverInfo"]["name"] = self.server_name or self.__class__.__name__
        return config

    def get_instructions(self) -> str:
        api = self.api
        lines = [
            f"This server exposes the {api.title} HTTP API ({len(api.operations)} operations"
            + (f", version {api.version}" if api.version else "") + ").",
        ]
        if self.disclosure == "progressive":
            lines.append(
                "Tools are disclosed progressively: use search_operations to find operations, "
                "describe_operation to read their parameters (this also adds them to the tool list), "
                "then call the operation tool directly or use call_operation."
            )
        else:
            lines.append("Every API operation is available as a tool; search_operations helps locate them.")
        if self.read_only:
            lines.append("The server is read-only: only GET/HEAD/OPTIONS operations are available.")
        lines.append("Prompts: api_overview, one tag_* prompt per API area and use_* prompts for operations.")
        return " ".join(lines)

    # -- disclosure ----------------------------------------------------------

    def is_operation_listed(self, name: str) -> bool:
        return self.disclosure == "all" or name in self._exposed

    def _expose(self, names: Iterable[str]) -> tuple[list[str], list[str]]:
        """Expose operations as tools. Returns ``(added, evicted)``."""
        added: list[str] = []
        evicted: list[str] = []
        if self.disclosure == "all":
            return added, evicted
        for name in names:
            if name in self._exposed:
                self._exposed.move_to_end(name)
                continue
            self._exposed[name] = None
            added.append(name)
            while len(self._exposed) > self.max_exposed_tools:
                old, _ = self._exposed.popitem(last=False)
                if old in added:
                    added.remove(old)
                else:
                    evicted.append(old)
        return added, evicted

    @property
    def exposed_operations(self) -> list[str]:
        if self.disclosure == "all":
            return sorted(self.api.operations)
        return list(self._exposed)

    _TOOL_DESCRIPTION_LIMIT = 300

    def _lean_input_schema(self, op: APIOperation) -> dict[str, Any]:
        """``op.input_schema`` with long argument descriptions shortened.

        ``tools/list`` stays compact; ``describe_operation`` returns the full
        schema.
        """
        cached = self._lean_schemas.get(op.name)
        if cached is not None:
            return cached
        limit = self._TOOL_DESCRIPTION_LIMIT
        properties: dict[str, Any] = {}
        for arg, schema in op.input_schema.get("properties", {}).items():
            description = schema.get("description") if isinstance(schema, dict) else None
            if isinstance(description, str) and len(description) > limit:
                schema = dict(schema)
                schema["description"] = description[:limit].rstrip() + "… (full text: describe_operation)"
            properties[arg] = schema
        lean = dict(op.input_schema)
        lean["properties"] = properties
        self._lean_schemas[op.name] = lean
        return lean

    def _operation_tool_definition(self, op: APIOperation) -> dict[str, Any]:
        description = op.summary
        if op.description and op.description != op.summary:
            description = f"{op.summary}\n\n{op.description[:1500]}"
        description = f"{description}\n\nHTTP: {op.method} {op.path}"
        if op.deprecated:
            description = "[DEPRECATED] " + description
        return {
            "name": op.name,
            "title": op.summary[:120],
            "description": description,
            "inputSchema": self._lean_input_schema(op),
            "annotations": op.annotations(),
        }

    def discover_tools(self) -> dict[str, Any]:
        tools = {tool["name"]: tool for tool in super().discover_tools()["tools"]}  # type: ignore[misc]
        for name in self.exposed_operations:
            op = self.api.operations.get(name)
            if op is not None:
                tools[name] = self._operation_tool_definition(op)
        return {"tools": sorted(tools.values(), key=lambda t: t["name"])}

    # -- meta tools ----------------------------------------------------------

    def _register_meta_tools(self) -> None:
        tag_names = self._active_tags()
        tag_schema: dict[str, Any] = {"type": "string", "description": "Only return operations with this tag."}
        if 0 < len(tag_names) <= 200:
            tag_schema["enum"] = tag_names
        read = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
        self.register_tool(  # type: ignore[attr-defined]
            "search_operations",
            self._meta_search,
            description=(
                f"Search the {self.api.title} operations by keywords (matches names, summaries, tags, "
                "paths and descriptions). Returns operation names to pass to describe_operation or "
                "call_operation. Leave query empty to browse, optionally filtered by tag or method."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Keywords, e.g. 'start virtual machine'."},
                    "tag": tag_schema,
                    "method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
                "additionalProperties": False,
            },
            annotations=read,
        )
        self.register_tool(  # type: ignore[attr-defined]
            "describe_operation",
            self._meta_describe,
            description=(
                "Show the full definition of an operation: HTTP method and path, parameters, "
                "request body and responses."
                + (" The operation is also added to the tool list so it can be called directly."
                   if self.disclosure == "progressive" and self.auto_expose else "")
            ),
            input_schema={
                "type": "object",
                "properties": {"operation": {"type": "string", "description": "Operation name from search_operations."}},
                "required": ["operation"],
                "additionalProperties": False,
            },
            annotations=read,
        )
        self.register_tool(  # type: ignore[attr-defined]
            "call_operation",
            self._meta_call_placeholder,
            description=(
                "Call any API operation by name with its arguments (see describe_operation for the "
                "argument schema). Path, query, header and body fields are all passed in 'arguments'."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "operation": {"type": "string", "description": "Operation name."},
                    "arguments": {"type": "object", "description": "Operation arguments.", "default": {}},
                },
                "required": ["operation"],
                "additionalProperties": False,
            },
            annotations={"readOnlyHint": self.read_only, "destructiveHint": not self.read_only,
                         "idempotentHint": False, "openWorldHint": True},
        )
        self.register_tool(  # type: ignore[attr-defined]
            "list_operation_tags",
            self._meta_tags,
            description="List the API areas (tags) with their descriptions and operation counts.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            annotations=read,
        )
        if self.disclosure == "progressive":
            self.register_tool(  # type: ignore[attr-defined]
                "expose_operations",
                self._meta_expose_placeholder,
                description=(
                    "Add operations to the tool list so they can be called directly. "
                    f"At most {self.max_exposed_tools} operations stay exposed; the least recently "
                    "used are removed first."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "operations": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 50},
                    },
                    "required": ["operations"],
                    "additionalProperties": False,
                },
                annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
                             "openWorldHint": False},
            )

    def _summary_row(self, op: APIOperation) -> dict[str, Any]:
        return {
            "name": op.name,
            "method": op.method,
            "path": op.path,
            "summary": op.summary[:200],
            "tags": op.tags,
            "listed": self.is_operation_listed(op.name),
            **({"deprecated": True} if op.deprecated else {}),
        }

    def _meta_search(self, query: str = "", tag: str | None = None, method: str | None = None,
                     limit: int = 10, offset: int = 0) -> dict[str, Any]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer between 1 and 100")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        results = self.api.search(query or "", tag=tag, method=method)
        page = results[offset: offset + limit]
        payload: dict[str, Any] = {
            "total": len(results),
            "operations": [self._summary_row(op) for _score, op in page],
        }
        if offset + limit < len(results):
            payload["nextOffset"] = offset + limit
        if not results:
            payload["hint"] = "No matches. Try fewer or broader keywords, or list_operation_tags."
        return payload

    def _get_operation(self, name: Any) -> APIOperation:
        if not isinstance(name, str) or not name:
            raise ValueError("'operation' must be a non-empty string")
        op = self.api.operations.get(name)
        if op is None:
            for candidate in self.api.operations.values():
                if candidate.operation_id == name:
                    return candidate
            matches = [o.name for _s, o in self.api.search(name)[:5]]
            hint = f" Did you mean: {', '.join(matches)}?" if matches else ""
            raise ValueError(f"Unknown operation '{name}'.{hint}")
        return op

    def describe(self, op: APIOperation) -> dict[str, Any]:
        responses: dict[str, Any] = {}
        depth = min(self.api.max_schema_depth, 4)
        for status, response in list(op.responses.items())[:12]:
            if not isinstance(response, dict):
                continue
            entry: dict[str, Any] = {"description": str(response.get("description") or "")[:500]}
            content = response.get("content") or {}
            schema = None
            if content:
                ctype = _pick_content_type(content)
                schema = (content.get(ctype) or {}).get("schema") if ctype else None
            elif "schema" in response:
                schema = response["schema"]
            if schema and str(status).startswith("2"):
                entry["schema"] = _prune_schema(_normalise_nullable(schema), 0, depth)
            responses[str(status)] = entry
        argument_locations = {
            arg: {"in": binding.location.replace("body_property", "body"),
                  **({"name": binding.wire} if binding.location != "body" and binding.wire != arg else {}),
                  **({"indexed": True} if binding.indexed else {})}
            for arg, binding in op.arguments.items()
        }
        description: dict[str, Any] = {
            "name": op.name,
            "operationId": op.operation_id,
            "method": op.method,
            "path": op.path,
            "summary": op.summary,
            "description": op.description[:6000],
            "tags": op.tags,
            "deprecated": op.deprecated,
            "inputSchema": op.input_schema,
            "argumentLocations": argument_locations,
            "responses": responses,
            "annotations": op.annotations(),
            "listed": self.is_operation_listed(op.name),
            "prompt": self._operation_prompt_name(op),
        }
        if op.body is not None:
            description["requestContentType"] = op.body.content_type
        return description

    def _meta_describe(self, operation: str) -> dict[str, Any]:
        return self.describe(self._get_operation(operation))

    def _meta_tags(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for op in self.api.operations.values():
            for tag in op.tags:
                counts[tag] = counts.get(tag, 0) + 1
        return {"tags": [
            {"name": tag, "description": self.api.tags.get(tag, "")[:300], "operations": counts[tag],
             "prompt": self._tag_prompt_name(tag)}
            for tag in sorted(counts)
        ]}

    def _meta_call_placeholder(self, operation: str, arguments: dict[str, Any] | None = None) -> None:
        raise RuntimeError("call_operation is dispatched by the OpenAPI server")  # pragma: no cover

    def _meta_expose_placeholder(self, operations: list[str]) -> None:
        raise RuntimeError("expose_operations is dispatched by the OpenAPI server")  # pragma: no cover

    # -- tools/call routing --------------------------------------------------

    def _route_tool_call(self, params: Mapping[str, Any]) -> tuple[str, Any] | None:
        """Return the special dispatch for a call, or ``None`` for the base class.

        Returns ``("operation", (op, arguments))``, ``("describe", name)`` or
        ``("expose", names)``. Raises ``ValueError`` for invalid parameters.
        """
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise ValueError("'arguments' must be an object")
        if name == "call_operation":
            unknown = sorted(set(arguments) - {"operation", "arguments"})
            if unknown:
                raise ValueError("Unrecognized parameter(s): " + ", ".join(unknown))
            op = self._get_operation(arguments.get("operation"))
            self._touch_exposure(op.name)
            op_args = arguments.get("arguments") or {}
            if not isinstance(op_args, dict):
                raise ValueError("'arguments' must be an object")
            return "operation", (op, op_args)
        if name == "describe_operation":
            return "describe", arguments
        if name == "expose_operations" and self.disclosure == "progressive":
            names = arguments.get("operations")
            if set(arguments) - {"operations"}:
                raise ValueError("Unrecognized parameter(s): " + ", ".join(sorted(set(arguments) - {"operations"})))
            if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
                raise ValueError("'operations' must be a non-empty array of operation names")
            if len(names) > 50:
                raise ValueError("At most 50 operations can be exposed per call")
            return "expose", [self._get_operation(n).name for n in names]
        if isinstance(name, str) and name in self.api.operations:
            self._touch_exposure(name)
            return "operation", (self.api.operations[name], arguments)
        return None

    def _touch_exposure(self, name: str) -> None:
        if self.disclosure == "progressive" and name in self._exposed:
            self._exposed.move_to_end(name)

    def _describe_and_expose(self, arguments: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
        unknown = sorted(set(arguments) - {"operation"})
        if unknown:
            raise ValueError("Unrecognized parameter(s): " + ", ".join(unknown))
        op = self._get_operation(arguments.get("operation"))
        changed = False
        if self.disclosure == "progressive" and self.auto_expose:
            added, evicted = self._expose([op.name])
            changed = bool(added or evicted)
        return self.describe(op), changed

    def _expose_result(self, names: list[str]) -> tuple[dict[str, Any], bool]:
        added, evicted = self._expose(names)
        payload = {"exposed": names, "added": added, "evicted": evicted, "listed": self.exposed_operations}
        return payload, bool(added or evicted)

    @staticmethod
    def _json_result(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "structuredContent": payload,
        }

    # -- request building ----------------------------------------------------

    def serialize_scalar(self, value: Any) -> str:
        """Serialise a scalar for a path, query, header or form value."""
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (dict, list)):
            return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        return str(value)

    def _coerce_argument(self, value: Any, schema: Mapping[str, Any], arg: str) -> Any:
        """Coerce stringy clients and validate the JSON Schema subset in requests."""
        expected = schema.get("type")
        types = expected if isinstance(expected, list) else [expected]
        if value is None:
            if "null" in types:
                return None
            raise ValueError(f"Argument '{arg}' must not be null")
        if isinstance(value, str) and "string" not in types:
            text = value.strip()
            if "integer" in types and re.fullmatch(r"-?\d+", text):
                value = int(text)
            elif "number" in types and re.fullmatch(r"-?\d+(\.\d+)?([eE][-+]?\d+)?", text):
                value = float(text) if any(c in text for c in ".eE") else int(text)
            elif "boolean" in types and text.lower() in ("true", "false", "1", "0"):
                value = text.lower() in ("true", "1")
            elif ("object" in types or "array" in types) and text[:1] in "[{":
                try:
                    value = json.loads(text)
                except json.JSONDecodeError:
                    pass
        if "string" in types and isinstance(value, (int, float)) and not isinstance(value, bool):
            if not ({"integer", "number"} & set(types)):
                value = str(value)

        checks = {
            "string": lambda v: isinstance(v, str),
            "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
            "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
            "boolean": lambda v: isinstance(v, bool),
            "array": lambda v: isinstance(v, list),
            "object": lambda v: isinstance(v, dict),
            "null": lambda v: v is None,
        }
        known = [kind for kind in types if kind in checks]
        if known and not any(checks[kind](value) for kind in known):
            raise ValueError(f"Argument '{arg}' must be of type {'/'.join(known)}")

        if "enum" in schema and value not in schema["enum"]:
            raise ValueError(f"Argument '{arg}' must be one of {schema['enum']}")
        if "const" in schema and value != schema["const"]:
            raise ValueError(f"Argument '{arg}' must equal {schema['const']!r}")

        if isinstance(value, str):
            length = len(value)
            if "minLength" in schema and length < int(schema["minLength"]):
                raise ValueError(f"Argument '{arg}' must contain at least {schema['minLength']} characters")
            if "maxLength" in schema and length > int(schema["maxLength"]):
                raise ValueError(f"Argument '{arg}' must contain at most {schema['maxLength']} characters")
            pattern = schema.get("pattern")
            if isinstance(pattern, str):
                try:
                    valid_pattern = re.search(pattern, value) is not None
                except re.error:
                    valid_pattern = True  # API dialect regexes need not be Python-compatible
                if not valid_pattern:
                    raise ValueError(f"Argument '{arg}' does not match the required pattern")

        if isinstance(value, (int, float)) and not isinstance(value, bool):
            for keyword, compare, text in (
                ("minimum", lambda n, bound: n >= bound, "at least"),
                ("maximum", lambda n, bound: n <= bound, "at most"),
                ("exclusiveMinimum", lambda n, bound: n > bound, "greater than"),
                ("exclusiveMaximum", lambda n, bound: n < bound, "less than"),
            ):
                if keyword in schema and isinstance(schema[keyword], (int, float)) and not compare(value, schema[keyword]):
                    raise ValueError(f"Argument '{arg}' must be {text} {schema[keyword]}")

        if isinstance(value, list):
            if "minItems" in schema and len(value) < int(schema["minItems"]):
                raise ValueError(f"Argument '{arg}' must contain at least {schema['minItems']} items")
            if "maxItems" in schema and len(value) > int(schema["maxItems"]):
                raise ValueError(f"Argument '{arg}' must contain at most {schema['maxItems']} items")
            if schema.get("uniqueItems") is True and any(value.count(item) > 1 for item in value):
                raise ValueError(f"Argument '{arg}' must contain unique items")
            item_schema = schema.get("items")
            if isinstance(item_schema, dict):
                value = [self._coerce_argument(item, item_schema, f"{arg}[{index}]")
                         for index, item in enumerate(value)]

        if isinstance(value, dict):
            if "minProperties" in schema and len(value) < int(schema["minProperties"]):
                raise ValueError(f"Argument '{arg}' must contain at least {schema['minProperties']} properties")
            if "maxProperties" in schema and len(value) > int(schema["maxProperties"]):
                raise ValueError(f"Argument '{arg}' must contain at most {schema['maxProperties']} properties")
            required = schema.get("required") or []
            missing = [name for name in required if name not in value]
            if missing:
                raise ValueError(f"Argument '{arg}' is missing required propert{'y' if len(missing) == 1 else 'ies'}: {', '.join(missing)}")
            properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
            extra_schema = schema.get("additionalProperties", True)
            converted: dict[str, Any] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise ValueError(f"Argument '{arg}' property names must be strings")
                prop_schema = properties.get(key)
                if isinstance(prop_schema, dict):
                    converted[key] = self._coerce_argument(item, prop_schema, f"{arg}.{key}")
                elif extra_schema is False:
                    raise ValueError(f"Argument '{arg}' has an unrecognized property '{key}'")
                elif isinstance(extra_schema, dict):
                    converted[key] = self._coerce_argument(item, extra_schema, f"{arg}.{key}")
                else:
                    converted[key] = item
            value = converted
        return value

    def _expand_indexed(self, arg: str, value: Any, schema: Mapping[str, Any]) -> list[tuple[str, Any]]:
        """``{"0": v, "1": w}`` -> ``[("0", v), ("1", w)]`` for an indexed family."""
        if not isinstance(value, Mapping):
            raise ValueError(f"Argument '{arg}' must be an object keyed by index, e.g. {{\"0\": ...}}")
        item_schema = schema.get("additionalProperties")
        item_schema = item_schema if isinstance(item_schema, Mapping) else {}
        pairs: list[tuple[str, Any]] = []
        for index, item in value.items():
            if not isinstance(index, str) or not re.fullmatch(r"[0-9]+", index):
                raise ValueError(f"Argument '{arg}' keys must be numeric indexes, got {index!r}")
            pairs.append((index, self._coerce_argument(item, item_schema, f"{arg}.{index}")))
        return pairs

    def prepare_request(self, op: APIOperation, arguments: Mapping[str, Any]) -> _PreparedRequest:
        """Validate tool arguments and build the HTTP request for ``op``."""
        if not isinstance(arguments, Mapping):
            raise ValueError("Operation arguments must be an object")
        unknown = sorted(set(arguments) - set(op.arguments))
        if unknown:
            raise ValueError(
                f"Unrecognized argument(s) for {op.name}: {', '.join(unknown)}. "
                f"Valid arguments: {', '.join(sorted(op.arguments)) or '(none)'}"
            )
        missing = [arg for arg in op.required_arguments if arguments.get(arg) is None]
        if missing:
            raise ValueError(f"Missing required argument(s) for {op.name}: {', '.join(missing)}")
        properties = op.input_schema.get("properties", {})
        path = op.path
        query: list[tuple[str, str]] = []
        headers: dict[str, str] = {"Accept": "application/json, */*;q=0.5", "User-Agent": _USER_AGENT}
        cookies: list[str] = []
        body_values: dict[str, Any] = {}
        raw_body: Any = None
        has_raw_body = False
        for arg, value in arguments.items():
            binding = op.arguments[arg]
            schema = properties.get(arg, {})
            if binding.indexed:
                if value is None:
                    continue
                expanded = [(binding.wire + index, item) for index, item in self._expand_indexed(arg, value, schema)]
                if binding.location == "query":
                    query.extend((key, self.serialize_scalar(item)) for key, item in expanded if item is not None)
                elif binding.location == "body_property":
                    body_values.update(expanded)
                else:
                    for key, item in expanded:
                        self._set_scalar(binding.location, key, item, headers, cookies)
                continue
            value = self._coerce_argument(value, schema, arg)
            if binding.location == "path":
                text = self.serialize_scalar(value)
                if value is None or text in ("", ".", ".."):
                    raise ValueError(f"Argument '{arg}' is not a valid path segment")
                path = path.replace("{" + binding.wire + "}", quote(text, safe=""))
            elif binding.location == "query":
                if value is None:
                    continue
                if isinstance(value, list):
                    if binding.explode:
                        query.extend((binding.wire, self.serialize_scalar(v)) for v in value)
                    else:
                        query.append((binding.wire, ",".join(self.serialize_scalar(v) for v in value)))
                else:
                    query.append((binding.wire, self.serialize_scalar(value)))
            elif binding.location in ("header", "cookie"):
                if value is not None:
                    self._set_scalar(binding.location, binding.wire, value, headers, cookies)
            elif binding.location == "body_property":
                body_values[binding.wire] = value
            elif binding.location == "body":
                raw_body = value
                has_raw_body = True
        if re.search(r"\{[^}/]+\}", path):
            raise ValueError(f"Unresolved path parameters in {path}")
        if cookies:
            headers["Cookie"] = "; ".join(cookies)
        # Operator-configured credentials always win over tool arguments.
        headers.update(self.api_headers)
        if self.api_query_params:
            fixed_names = set(self.api_query_params)
            query = [(name, value) for name, value in query if name not in fixed_names]
            query.extend(self.api_query_params.items())
        body: bytes | None = None
        if op.body is not None and (has_raw_body or body_values):
            payload = raw_body if has_raw_body else body_values
            body, content_type = self._encode_body(payload, op.body.content_type)
            headers["Content-Type"] = content_type
        url = self.base_url + path
        if query:
            url += ("&" if "?" in url else "?") + urlencode(query)
        return _PreparedRequest(method=op.method, url=url, headers=headers, body=body)

    def _set_scalar(self, location: str, name: str, value: Any, headers: dict[str, str], cookies: list[str]) -> None:
        text = self.serialize_scalar(value)
        token = r"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
        if location == "header":
            if not re.fullmatch(token, name) or any(c in text for c in "\r\n\0"):
                raise ValueError(f"Header '{name}' has an invalid name or value")
            headers[name] = text
        elif location == "cookie":
            if not re.fullmatch(token, name):
                raise ValueError(f"Cookie '{name}' has an invalid name")
            cookies.append(f"{name}={quote(text, safe='')}")

    def _encode_body(self, payload: Any, content_type: str) -> tuple[bytes, str]:
        media = content_type.split(";")[0].strip().lower()
        if media in _JSON_TYPES or media.endswith("+json"):
            return json.dumps(payload, ensure_ascii=False).encode("utf-8"), content_type
        if media == _FORM_TYPE:
            if not isinstance(payload, Mapping):
                raise ValueError("Form request bodies must be objects")
            pairs: list[tuple[str, str]] = []
            for key, value in payload.items():
                if value is None:
                    continue
                if isinstance(value, list):
                    pairs.extend((key, self.serialize_scalar(v)) for v in value)
                else:
                    pairs.append((key, self.serialize_scalar(value)))
            return urlencode(pairs).encode("utf-8"), content_type
        if media == _MULTIPART_TYPE:
            if not isinstance(payload, Mapping):
                raise ValueError("Multipart request bodies must be objects")
            boundary = f"umcp-{uuid.uuid4().hex}"
            chunks: list[bytes] = []
            for key, value in payload.items():
                if value is None:
                    continue
                disposition = f'form-data; name="{key}"'
                if isinstance(value, Mapping) and "content" in value:
                    filename = str(value.get("filename") or key).replace('"', "")
                    disposition += f'; filename="{filename}"'
                    data = str(value["content"]).encode("utf-8")
                else:
                    data = self.serialize_scalar(value).encode("utf-8")
                chunks.append(f"--{boundary}\r\nContent-Disposition: {disposition}\r\n\r\n".encode() + data + b"\r\n")
            chunks.append(f"--{boundary}--\r\n".encode())
            return b"".join(chunks), f"{_MULTIPART_TYPE}; boundary={boundary}"
        if isinstance(payload, (bytes, bytearray)):
            return bytes(payload), content_type
        if isinstance(payload, str):
            return payload.encode("utf-8"), content_type
        return json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json"

    # -- request execution ---------------------------------------------------

    def send_request(self, prepared: _PreparedRequest) -> _APIResponse:
        """Perform the HTTP request synchronously with ``urllib``."""
        request = Request(prepared.url, data=prepared.body, headers=prepared.headers, method=prepared.method)
        try:
            response = self._opener.open(request, timeout=self.request_timeout)
        except HTTPError as exc:
            response = exc
        except (URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            return _APIResponse(0, "", "", b"", False, error=f"Request failed: {reason}")
        try:
            data = response.read(self.max_response_bytes + 1)
        except (TimeoutError, OSError) as exc:
            return _APIResponse(0, "", "", b"", False, error=f"Reading the response failed: {exc}")
        finally:
            response.close()
        truncated = len(data) > self.max_response_bytes
        return _APIResponse(
            status=getattr(response, "status", None) or response.code,
            reason=str(getattr(response, "reason", "") or ""),
            content_type=response.headers.get("Content-Type", "") if response.headers else "",
            body=data[: self.max_response_bytes],
            truncated=truncated,
        )

    def transform_response(self, op: APIOperation, status: int, data: Any) -> Any:
        """Hook for API-specific response shaping (e.g. unwrapping envelopes)."""
        return data

    def format_response(self, op: APIOperation, response: _APIResponse) -> dict[str, Any]:
        if response.error:
            return {"content": [{"type": "text", "text": response.error}], "isError": True}
        media = response.content_type.split(";")[0].strip().lower()
        data: Any
        is_json = media in _JSON_TYPES or media.endswith("+json")
        if not response.body:
            data = None
        elif is_json and not response.truncated:
            try:
                data = json.loads(response.body)
            except ValueError:
                data = response.body.decode("utf-8", errors="replace")
        elif media.startswith("text/") or is_json or media in ("application/xml", "application/yaml", ""):
            data = response.body.decode("utf-8", errors="replace")
        else:
            data = f"<{len(response.body)} bytes of {media or 'binary data'}>"
        is_error = response.status >= 400
        if not is_error:
            data = self.transform_response(op, response.status, data)
        if data is None:
            text = f"HTTP {response.status} {response.reason}".strip()
        elif isinstance(data, str):
            text = data
        else:
            text = json.dumps(data, ensure_ascii=False)
        truncated = response.truncated
        if len(text) > self.max_result_chars:
            text = text[: self.max_result_chars]
            truncated = True
        if truncated:
            text += "\n[Response truncated; narrow the request with filters or pagination parameters.]"
        if is_error:
            text = f"HTTP {response.status} {response.reason}: {text}".strip()
        result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
        if is_error:
            result["isError"] = True
        elif isinstance(data, dict) and not truncated:
            result["structuredContent"] = data
        return result

    # -- prompts -------------------------------------------------------------

    @staticmethod
    def _tag_prompt_name(tag: str) -> str:
        return "tag_" + _sanitize_name(tag).lower()

    @staticmethod
    def _operation_prompt_name(op: APIOperation) -> str:
        return "use_" + op.name

    def _prompt_definition(self, name: str, description: str, arguments: list[dict[str, Any]]) -> dict[str, Any]:
        schema: dict[str, Any] = {"type": "object", "properties": {}, "additionalProperties": False}
        required = []
        for arg in arguments:
            schema["properties"][arg["name"]] = {"type": "string", "description": arg.get("description", "")}
            if arg.get("required"):
                required.append(arg["name"])
        if required:
            schema["required"] = required
        return {"name": name, "description": description, "arguments": arguments, "inputSchema": schema,
                "categories": ["api"]}

    _GOAL_ARGUMENT = {"name": "goal", "description": "What you want to achieve with the API.", "required": False}

    def _operation_prompt_arguments(self, op: APIOperation) -> list[dict[str, Any]]:
        props = op.input_schema.get("properties", {})
        args = [dict(self._GOAL_ARGUMENT)]
        for arg in op.required_arguments:
            if arg == "goal":
                continue
            args.append({"name": arg, "description": str(props.get(arg, {}).get("description", ""))[:200],
                         "required": False})
        return args

    def _generated_prompts(self, *, listed_only: bool) -> dict[str, dict[str, Any]]:
        if not self.generate_prompts:
            return {}
        prompts: dict[str, dict[str, Any]] = {}
        prompts["api_overview"] = self._prompt_definition(
            "api_overview",
            f"Orientation for the {self.api.title} API: areas, authentication notes and how to find operations.",
            [dict(self._GOAL_ARGUMENT)],
        )
        for prompt_name, tag in self._tag_prompt_names.items():
            description = self.api.tags.get(tag) or f"Operations tagged {tag}"
            prompts[prompt_name] = self._prompt_definition(
                prompt_name, f"Work with {tag}: {description[:200]}", [dict(self._GOAL_ARGUMENT)]
            )
        for name, op in self.api.operations.items():
            if listed_only and not self.is_operation_listed(name):
                continue
            prompt_name = self._operation_prompt_name(op)
            prompts[prompt_name] = self._prompt_definition(
                prompt_name, f"Plan a {op.method} {op.path} call: {op.summary[:200]}",
                self._operation_prompt_arguments(op),
            )
        return prompts

    def discover_prompts(self) -> dict[str, Any]:
        prompts = {p["name"]: p for p in super().discover_prompts()["prompts"]}  # type: ignore[misc]
        prompts.update(self._generated_prompts(listed_only=True))
        return {"prompts": sorted(prompts.values(), key=lambda p: p["name"])}

    def _find_generated_prompt(self, name: Any) -> tuple[str, Any] | None:
        if not self.generate_prompts or not isinstance(name, str):
            return None
        if name == "api_overview":
            return "overview", None
        if name in self._tag_prompt_names:
            return "tag", self._tag_prompt_names[name]
        if name.startswith("use_") and name[4:] in self.api.operations:
            return "operation", self.api.operations[name[4:]]
        return None

    def render_prompt(self, kind: str, target: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(arguments, Mapping):
            raise ValueError("Prompt arguments must be an object")
        if kind == "operation":
            allowed = {a["name"] for a in self._operation_prompt_arguments(target)}
        else:
            allowed = {"goal"}
        unknown = sorted(set(arguments) - allowed)
        if unknown:
            raise ValueError("Unrecognized parameter(s): " + ", ".join(unknown))
        for key, value in arguments.items():
            if not isinstance(value, str):
                raise ValueError(f"Prompt argument '{key}' must be a string")
        goal = str(arguments.get("goal") or "").strip()
        if kind == "overview":
            text, description = self._render_overview(goal), f"{self.api.title} overview"
        elif kind == "tag":
            text, description = self._render_tag(target, goal), f"{self.api.title}: {target}"
        else:
            text = self._render_operation(target, goal, arguments)
            description = f"{target.method} {target.path}"
        return {"description": description, "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}

    def _render_overview(self, goal: str) -> str:
        api = self.api
        counts: dict[str, int] = {}
        for op in api.operations.values():
            for tag in op.tags:
                counts[tag] = counts.get(tag, 0) + 1
        lines = [f"# {api.title}" + (f" (version {api.version})" if api.version else ""), ""]
        if api.description:
            lines += [api.description.strip()[:3000], ""]
        lines.append(f"Base URL: {self.base_url}")
        lines.append(f"Operations available: {len(api.operations)}" + (" (read-only)" if self.read_only else ""))
        lines += ["", "## API areas"]
        for tag in sorted(counts):
            desc = api.tags.get(tag, "")
            lines.append(f"- {tag} ({counts[tag]} operations)" + (f": {desc[:160]}" if desc else ""))
        lines += [
            "",
            "## How to work with this API",
            "1. Use search_operations with a few keywords (or a tag) to find candidate operations.",
            "2. Use describe_operation to read the parameters and response format before calling.",
            "3. Call the operation tool directly, or use call_operation with the operation name and arguments.",
            "4. Prefer read-only (GET) operations to confirm state before changing anything, and "
            "confirm destructive operations with the user.",
        ]
        if goal:
            lines += ["", f"Goal: {goal}", "Identify the operations needed for this goal, then proceed step by step."]
        return "\n".join(lines)

    def _render_tag(self, tag: str, goal: str) -> str:
        ops = [op for op in self.api.operations.values() if tag in op.tags]
        lines = [f"# {self.api.title}: {tag}", ""]
        if self.api.tags.get(tag):
            lines += [self.api.tags[tag].strip()[:2000], ""]
        lines.append(f"## Operations ({len(ops)})")
        for op in sorted(ops, key=lambda o: (o.path, o.method))[:100]:
            marker = " [deprecated]" if op.deprecated else ""
            lines.append(f"- {op.name}: {op.method} {op.path} — {op.summary[:160]}{marker}")
        if len(ops) > 100:
            lines.append(f"- ... {len(ops) - 100} more; use search_operations with tag='{tag}'.")
        lines += ["", "Use describe_operation to see arguments, then call the operation."]
        if goal:
            lines += ["", f"Goal: {goal}", "Choose the operations from this area that achieve the goal."]
        return "\n".join(lines)

    def _render_operation(self, op: APIOperation, goal: str, arguments: Mapping[str, Any]) -> str:
        props = op.input_schema.get("properties", {})
        required = set(op.required_arguments)
        lines = [f"# {op.summary}", "", f"Operation: `{op.name}` — {op.method} {op.path}"]
        if op.deprecated:
            lines.append("This operation is deprecated.")
        if op.description and op.description != op.summary:
            lines += ["", op.description.strip()[:3000]]
        if props:
            lines += ["", "## Arguments"]
            for arg, schema in props.items():
                location = op.arguments[arg].location.replace("body_property", "body")
                type_name = schema.get("type", "any")
                if isinstance(type_name, list):
                    type_name = "|".join(map(str, type_name))
                req = "required" if arg in required else "optional"
                desc = str(schema.get("description", "")).replace("\n", " ")[:200]
                lines.append(f"- {arg} ({location}, {type_name}, {req}): {desc}")
        provided = {k: v for k, v in arguments.items() if k != "goal" and v}
        if provided:
            lines += ["", "## Known values"] + [f"- {k} = {v}" for k, v in provided.items()]
        missing = [a for a in op.required_arguments if a not in provided]
        lines += ["", "## Instructions"]
        if missing:
            lines.append(f"Determine values for: {', '.join(missing)} (search related GET operations if needed).")
        lines.append(f"Then call the `{op.name}` tool (or call_operation with operation='{op.name}').")
        if not op.read_only:
            lines.append("This operation changes state; confirm the intent with the user before calling it.")
        if goal:
            lines += ["", f"Goal: {goal}"]
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Concrete servers
# ---------------------------------------------------------------------------


class OpenAPIMCPServer(_OpenAPIServerMixin, MCPServer):
    """Synchronous MCP server generated from an OpenAPI/Swagger description.

    Subclass it to add API-specific behaviour (authentication, response
    shaping, extra ``tool_*``/``prompt_*`` methods) as with ``MCPServer``.
    """

    def __init__(self, spec: str | Path | Mapping[str, Any] | list[Any] | APISpec, **options: Any):
        MCPServer.__init__(self)
        self._init_openapi(spec, **options)

    def _notify_disclosure_changed(self) -> None:
        self.notify_tool_list_changed()
        if self.generate_prompts:
            self.notify_prompt_list_changed()

    def handle_tools_call(self, request_id: str | int | None, params: dict[str, Any]) -> dict[str, Any]:
        try:
            route = self._route_tool_call(params)
            if route is None:
                return super().handle_tools_call(request_id, params)
            kind, value = route
            if kind == "describe":
                payload, changed = self._describe_and_expose(value)
                if changed:
                    self._notify_disclosure_changed()
                return self.create_response(request_id, self._json_result(payload), None)
            if kind == "expose":
                payload, changed = self._expose_result(value)
                if changed:
                    self._notify_disclosure_changed()
                return self.create_response(request_id, self._json_result(payload), None)
            op, arguments = value
            prepared = self.prepare_request(op, arguments)
        except ValueError as exc:
            return self.create_response(request_id, None, self.create_error(-32602, str(exc)))
        self.raise_if_cancelled()
        self.logger.info("API CALL: %s %s (%s)", op.method, op.path, op.name)
        result = self.format_response(op, self.send_request(prepared))
        return self.create_response(request_id, result, None)

    def handle_prompt_get(self, request_id: str | int | None, params: dict[str, Any]) -> dict[str, Any]:
        found = self._find_generated_prompt(params.get("name"))
        if found is None:
            return super().handle_prompt_get(request_id, params)
        try:
            result = self.render_prompt(found[0], found[1], params.get("arguments") or {})
        except ValueError as exc:
            return self.create_response(request_id, None, self.create_error(-32602, str(exc)))
        return self.create_response(request_id, result, None)


class AsyncOpenAPIMCPServer(_OpenAPIServerMixin, AsyncMCPServer):
    """Asynchronous variant of :class:`OpenAPIMCPServer`.

    HTTP calls run in worker threads so slow APIs do not block the event loop.
    """

    def __init__(self, spec: str | Path | Mapping[str, Any] | list[Any] | APISpec, **options: Any):
        AsyncMCPServer.__init__(self)
        self._init_openapi(spec, **options)

    async def _notify_disclosure_changed(self) -> None:
        await self.notify_tool_list_changed()
        if self.generate_prompts:
            await self.notify_prompt_list_changed()

    async def handle_tools_call_async(self, request_id: int, params: dict[str, Any]) -> dict[str, Any]:
        try:
            route = self._route_tool_call(params)
            if route is None:
                return await super().handle_tools_call_async(request_id, params)
            kind, value = route
            if kind == "describe":
                payload, changed = self._describe_and_expose(value)
                if changed:
                    await self._notify_disclosure_changed()
                return self.create_response(request_id, self._json_result(payload), None)
            if kind == "expose":
                payload, changed = self._expose_result(value)
                if changed:
                    await self._notify_disclosure_changed()
                return self.create_response(request_id, self._json_result(payload), None)
            op, arguments = value
            prepared = self.prepare_request(op, arguments)
        except ValueError as exc:
            return self.create_response(request_id, None, self.create_error(-32602, str(exc)))
        self.raise_if_cancelled()
        self.logger.info("API CALL: %s %s (%s)", op.method, op.path, op.name)
        response = await asyncio.to_thread(self.send_request, prepared)
        self.raise_if_cancelled()
        return self.create_response(request_id, self.format_response(op, response), None)

    async def handle_prompt_get_async(self, request_id: str | int | None, params: dict[str, Any]) -> dict[str, Any]:
        found = self._find_generated_prompt(params.get("name"))
        if found is None:
            return await super().handle_prompt_get_async(request_id, params)
        try:
            result = self.render_prompt(found[0], found[1], params.get("arguments") or {})
        except ValueError as exc:
            return self.create_response(request_id, None, self.create_error(-32602, str(exc)))
        return self.create_response(request_id, result, None)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def _env_pairs(values: list[str], option: str) -> dict[str, str]:
    """Parse ``NAME=ENV_VAR`` options, reading secrets from the environment."""
    result: dict[str, str] = {}
    for item in values:
        name, sep, env_name = item.partition("=")
        if not sep or not name or not env_name:
            raise SystemExit(f"{option} expects NAME=ENV_VAR, got {item!r}")
        if env_name not in environ:
            raise SystemExit(f"{option}: environment variable {env_name} is not set")
        result[name.strip()] = environ[env_name]
    return result


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Serve an API described by OpenAPI/Swagger (or a converted format) as an MCP server.",
        epilog="Transport options (--port, --http, --sse, --tcp, --host, --endpoint...) are passed to umcp.",
    )
    parser.add_argument("--spec", help="Path or URL of a single API description.")
    parser.add_argument("--config", help="YAML/JSON file mounting multiple adapters at URL paths.")
    parser.add_argument("--converter", metavar="MODULE:FUNCTION",
                        help="Convert a non-OpenAPI description, e.g. umcp_apidoc:apidoc_to_openapi.")
    parser.add_argument("--base-url", help="API base URL (overrides the servers entry).")
    parser.add_argument("--header-env", action="append", default=[], metavar="HEADER=ENV",
                        help="Send HEADER with the value of environment variable ENV.")
    parser.add_argument("--query-env", action="append", default=[], metavar="PARAM=ENV",
                        help="Add query parameter PARAM with the value of environment variable ENV.")
    parser.add_argument("--bearer-env", metavar="ENV", help="Send 'Authorization: Bearer $ENV'.")
    parser.add_argument("--disclosure", choices=DISCLOSURE_MODES, default="progressive")
    parser.add_argument("--read-only", action="store_true", help="Only expose GET/HEAD/OPTIONS operations.")
    parser.add_argument("--tag", action="append", dest="include_tags", help="Only include operations with this tag.")
    parser.add_argument("--exclude-tag", action="append", dest="exclude_tags")
    parser.add_argument("--max-exposed", type=int, default=32)
    parser.add_argument("--no-prompts", action="store_true")
    parser.add_argument("--insecure", action="store_true", help="Do not verify TLS certificates.")
    parser.add_argument("--ca-file", help="CA bundle for TLS verification.")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--name", help="Server name reported to clients.")
    parser.add_argument("--auth-keys", metavar="FILE",
                        help="Require MCP clients to send an API key from this YAML/JSON key file (see docs/AUTH.md).")
    parser.add_argument("--async", dest="use_async", action="store_true", help="Use the asyncio server.")
    return parser


def main(argv_: list[str] | None = None) -> None:
    import sys

    args, transport_args = build_arg_parser().parse_known_args(argv_ if argv_ is not None else sys.argv[1:])
    if bool(args.config) == bool(args.spec):
        raise SystemExit("provide exactly one of --spec or --config")
    if args.config:
        streamable_transport = "--http" in transport_args
        for index, arg in enumerate(transport_args[:-1]):
            if arg == "--transport" and transport_args[index + 1] == "streamable-http":
                streamable_transport = True
                break
        if not streamable_transport:
            raise SystemExit("--config requires --http or --transport streamable-http so adapters can be mounted by path")
        from umcp_openapi_hub import AsyncOpenAPIAdapterHub, OpenAPIAdapterHub

        hub_cls = AsyncOpenAPIAdapterHub if args.use_async else OpenAPIAdapterHub
        try:
            server = hub_cls(args.config, auth_keys=args.auth_keys)
        except ValueError as exc:
            raise SystemExit(f"invalid adapter config: {exc}") from exc
        server.run(transport_args)
        return
    headers = _env_pairs(args.header_env, "--header-env")
    if args.bearer_env:
        if args.bearer_env not in environ:
            raise SystemExit(f"--bearer-env: environment variable {args.bearer_env} is not set")
        headers["Authorization"] = f"Bearer {environ[args.bearer_env]}"
    server_cls = AsyncOpenAPIMCPServer if args.use_async else OpenAPIMCPServer
    extra: dict[str, Any] = {}
    if args.auth_keys:
        from umcp_auth import APIKeyAuthMixin

        server_cls = type(f"Keyed{server_cls.__name__}", (APIKeyAuthMixin, server_cls), {})
        extra["auth_keys"] = args.auth_keys
    server = server_cls(
        args.spec,
        **extra,
        converter=load_converter(args.converter) if args.converter else None,
        base_url=args.base_url,
        headers=headers,
        query_params=_env_pairs(args.query_env, "--query-env"),
        disclosure=args.disclosure,
        read_only=args.read_only,
        include_tags=args.include_tags,
        exclude_tags=args.exclude_tags,
        max_exposed_tools=args.max_exposed,
        generate_prompts=not args.no_prompts,
        verify_tls=not args.insecure,
        ca_file=args.ca_file,
        timeout=args.timeout,
        server_name=args.name,
    )
    server.run(transport_args)


if __name__ == "__main__":
    main()
