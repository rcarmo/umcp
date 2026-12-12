from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from http import HTTPStatus
from inspect import ismethod
from secrets import token_hex
from threading import Lock
from types import MappingProxyType
from typing import Any
from urllib.parse import urlparse, urlsplit

# Newest first: initialize falls back to the first entry.
SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
# Streamable HTTP clients that omit MCP-Protocol-Version without a session.
HTTP_DEFAULT_PROTOCOL_VERSION = "2025-03-26"
SINGLETON_HTTP_HEADERS = frozenset({
    "host",
    "authorization",
    "origin",
    "accept",
    "content-type",
    "mcp-protocol-version",
    "mcp-session-id",
    "content-length",
    "transfer-encoding",
})

@dataclass(frozen=True, slots=True)
class MCPPrincipal:
    name: str
    roles: tuple[str, ...] = ()
    metadata: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "roles", tuple(self.roles))
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True, slots=True)
class MCPRequestContext:
    transport: str | None = None
    request_id: str | int | None = None
    progress_token: str | int | None = None
    protocol_version: str | None = None
    session_id: str | None = None
    principal: str | None = None
    peer: str | None = None
    path: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "headers", MappingProxyType(dict(self.headers)))


@dataclass(frozen=True, slots=True)
class MCPHTTPResponse:
    status: int
    body: bytes = b""
    content_type: str | None = None
    headers: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "headers", tuple(self.headers))


@dataclass(slots=True)
class MCPCancellationState:
    cancelled: bool = False
    _lock: Lock = field(default_factory=Lock, repr=False)

    def mark_cancelled(self) -> None:
        with self._lock:
            self.cancelled = True

    def is_cancelled(self) -> bool:
        with self._lock:
            return self.cancelled


@dataclass(frozen=True, slots=True)
class MCPRequestRuntime:
    progress_token: str | int | None = None
    cancellation: MCPCancellationState | None = None
    progress_callback: Callable[[float | int, float | int | None, str | None], Any] | None = None


_NO_STRUCTURED_CONTENT = object()


@dataclass(frozen=True, slots=True)
class MCPToolResult:
    """An explicit ``tools/call`` result.

    Return this from a tool to send content other than one text item:
    images, audio, resource links or embedded resources, an ``isError``
    result, or separate text and structured content.
    """

    content: Sequence[Mapping[str, Any]] = ()
    structured_content: Any = _NO_STRUCTURED_CONTENT
    is_error: bool = False
    meta: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "content", tuple(self.content))

    @property
    def has_structured_content(self) -> bool:
        return self.structured_content is not _NO_STRUCTURED_CONTENT

    def to_result(self, protocol_version: str | None) -> dict[str, Any]:
        """Build the wire result for the negotiated *protocol_version*."""
        content: list[dict[str, Any]] = []
        for index, item in enumerate(self.content):
            if not isinstance(item, Mapping) or not isinstance(item.get("type"), str):
                raise ValueError(f"content[{index}] must be an object with a string 'type'")
            if item["type"] == "resource_link" and not protocol_version_at_least(protocol_version, "2025-06-18"):
                content.append(_resource_link_as_text(item))
            else:
                content.append(dict(item))
        result: dict[str, Any] = {"content": content}
        if self.has_structured_content:
            result["structuredContent"] = self.structured_content
        if self.is_error:
            result["isError"] = True
        if self.meta:
            result["_meta"] = dict(self.meta)
        return result


def text_content(text: str) -> dict[str, Any]:
    """Build a text content item."""
    return {"type": "text", "text": text}


def resource_link(
    uri: str,
    name: str,
    *,
    title: str | None = None,
    description: str | None = None,
    mime_type: str | None = None,
    size: int | None = None,
) -> dict[str, Any]:
    """Build a ``resource_link`` content item (MCP 2025-06-18 and newer).

    Older clients receive the link as a text item instead.
    """
    item: dict[str, Any] = {"type": "resource_link", "uri": uri, "name": name}
    if title:
        item["title"] = title
    if description:
        item["description"] = description
    if mime_type:
        item["mimeType"] = mime_type
    if size is not None:
        item["size"] = size
    return item


def _resource_link_as_text(item: Mapping[str, Any]) -> dict[str, Any]:
    label = item.get("title") or item.get("name") or "resource"
    return {"type": "text", "text": f"{label}: {item.get('uri', '')}"}


class MCPRequestCancelled(RuntimeError):
    pass


_request_context: ContextVar[MCPRequestContext | None] = ContextVar(
    "umcp_request_context",
    default=None,
)

_request_runtime: ContextVar[MCPRequestRuntime | None] = ContextVar(
    "umcp_request_runtime",
    default=None,
)


def set_request_context(ctx: MCPRequestContext):
    return _request_context.set(ctx)


def reset_request_context(token) -> None:
    _request_context.reset(token)


def get_request_context() -> MCPRequestContext:
    return _request_context.get() or MCPRequestContext()


def set_request_runtime(runtime: MCPRequestRuntime | None):
    return _request_runtime.set(runtime)


def reset_request_runtime(token) -> None:
    _request_runtime.reset(token)


def get_request_runtime() -> MCPRequestRuntime | None:
    return _request_runtime.get()


# Where request-related messages (progress, request log messages) go while a
# transport handles one request: the request's own SSE stream or connection.
_message_sink: ContextVar[Callable[[str], None] | None] = ContextVar("umcp_message_sink", default=None)


def set_message_sink(sink: Callable[[str], None] | None):
    return _message_sink.set(sink)


def reset_message_sink(token) -> None:
    _message_sink.reset(token)


def get_message_sink() -> Callable[[str], None] | None:
    return _message_sink.get()


def related_message_route(method: str) -> tuple[str, Callable[[str], None] | set[str] | None]:
    """Decide where a request-related message goes.

    Returns ``("sink", callable)`` for the request's own stream or connection,
    ``("sessions", {id})`` for the requesting HTTP session, ``("drop", None)``
    when an HTTP request has no channel for it, or ``("default", None)`` for
    stdio and code running outside a request.
    """
    sink = get_message_sink()
    if sink is not None:
        return "sink", sink
    context = get_request_context()
    if context.transport in ("streamable-http", "sse"):
        if context.session_id:
            return "sessions", {context.session_id}
        return "drop", None
    return "default", None


def get_progress_token() -> str | int | None:
    runtime = get_request_runtime()
    if runtime is not None:
        return runtime.progress_token
    return get_request_context().progress_token


def is_request_cancelled() -> bool:
    runtime = get_request_runtime()
    return bool(runtime and runtime.cancellation and runtime.cancellation.is_cancelled())


def raise_if_cancelled() -> None:
    if is_request_cancelled():
        raise MCPRequestCancelled("Request cancelled")


def exact_or_fallback(accepted: str | None, preferred: str) -> str:
    if accepted in SUPPORTED_PROTOCOL_VERSIONS:
        return accepted  # exact match
    return preferred


def protocol_version_at_least(version: str | None, minimum: str) -> bool:
    """Return whether a negotiated *version* is *minimum* or newer.

    Unknown or missing versions count as older, so callers keep the
    behaviour of the earliest revision they support.
    """
    return version in SUPPORTED_PROTOCOL_VERSIONS and version >= minimum


def current_protocol_version() -> str | None:
    """Return the protocol version negotiated for the current request."""
    return get_request_context().protocol_version


def initialize_result_version(response: Mapping[str, Any] | None) -> str | None:
    """Return the version from a successful ``initialize`` response, if any."""
    result = response.get("result") if isinstance(response, Mapping) else None
    if not isinstance(result, Mapping) or "serverInfo" not in result:
        return None
    version = result.get("protocolVersion")
    return version if version in SUPPORTED_PROTOCOL_VERSIONS else None


WRAP_RESULT_KEY = "x-umcp-wrap-result"


def object_output_schema(schema: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return an MCP-valid tool ``outputSchema`` for *schema*.

    MCP requires ``outputSchema`` to describe an object and
    ``structuredContent`` to be one. Plain ``str`` results stay text-only
    (``None``); any other non-object schema is wrapped as
    ``{"result": ...}`` and marked so tool results are wrapped the same way.
    """
    if schema is None:
        return None
    if schema.get("type") == "object":
        return dict(schema)
    if set(schema) == {"type"} and schema["type"] == "string":
        return None
    return {"type": "object", "properties": {"result": dict(schema)}, "required": ["result"], WRAP_RESULT_KEY: True}


def advertised_tool(tool: Mapping[str, Any]) -> dict[str, Any]:
    """Return *tool* as listed to clients, without umcp's internal schema marker."""
    schema = tool.get("outputSchema")
    if not isinstance(schema, Mapping) or WRAP_RESULT_KEY not in schema:
        return dict(tool)
    return {**tool, "outputSchema": {k: v for k, v in schema.items() if k != WRAP_RESULT_KEY}}


_TOOL_NAME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-.")


def prefixed_methods(obj: Any, prefix: str) -> list[tuple[str, Any]]:
    """Return ``(name, bound_method)`` pairs whose names start with *prefix*, sorted by name.

    Equivalent to filtering ``inspect.getmembers(obj, ismethod)`` by name, but
    only reads matching attributes, so discovery does not evaluate unrelated
    properties and does not slow down as the server class grows.
    """
    found: list[tuple[str, Any]] = []
    for name in sorted(dir(obj)):
        if not name.startswith(prefix):
            continue
        try:
            member = getattr(obj, name)
        except AttributeError:
            continue
        if ismethod(member):
            found.append((name, member))
    return found


def is_recommended_tool_name(name: str) -> bool:
    """Return whether *name* follows the MCP 2025-11-25 tool-name guidance."""
    return 1 <= len(name) <= 128 and all(char in _TOOL_NAME_CHARS for char in name)


def add_display_metadata(
    meta: dict[str, Any],
    *,
    title: str | None = None,
    icons: Sequence[Mapping[str, Any]] | None = None,
) -> None:
    """Add optional ``title`` (2025-06-18) and ``icons`` (2025-11-25) fields."""
    if title:
        meta["title"] = title
    if icons:
        for index, icon in enumerate(icons):
            if not isinstance(icon, Mapping) or not isinstance(icon.get("src"), str):
                raise ValueError(f"icons[{index}] must be an object with a string 'src'")
        meta["icons"] = [dict(icon) for icon in icons]


UMCP_VERSION = "0.4.0"


def server_implementation(server: Any) -> dict[str, Any]:
    """Build the ``serverInfo`` Implementation object from server attributes.

    ``server_name`` defaults to the class name and ``server_version`` to the
    umcp release. ``server_title`` (2025-06-18) and ``server_description``,
    ``server_website_url`` and ``server_icons`` (2025-11-25) are included only
    when set; older clients ignore fields they do not know.
    """
    info: dict[str, Any] = {
        "name": getattr(server, "server_name", None) or type(server).__name__,
        "version": getattr(server, "server_version", None) or UMCP_VERSION,
    }
    add_display_metadata(info, title=getattr(server, "server_title", None), icons=getattr(server, "server_icons", None))
    description = getattr(server, "server_description", None)
    if description:
        info["description"] = description
    website = getattr(server, "server_website_url", None)
    if website:
        info["websiteUrl"] = website
    return info


def protocol_version_error(version: str | None) -> dict[str, object]:
    """Build an actionable HTTP error for a missing or unsupported MCP version."""
    payload: dict[str, object] = {
        "error": (
            "missing MCP-Protocol-Version header"
            if version is None
            else "unsupported MCP-Protocol-Version header"
        ),
        "expected": SUPPORTED_PROTOCOL_VERSIONS[0],
        "supported": list(SUPPORTED_PROTOCOL_VERSIONS),
    }
    if version is not None:
        payload["received"] = version
    return payload


def is_jsonrpc_object(value: Any) -> bool:
    return isinstance(value, dict)


def is_valid_jsonrpc_id(value: Any) -> bool:
    """Accept interoperable JSON-RPC IDs: strings, integers, or null."""
    return value is None or isinstance(value, (str, int)) and not isinstance(value, bool)


def is_valid_jsonrpc_response(value: Mapping[str, Any]) -> bool:
    if "id" not in value or not is_valid_jsonrpc_id(value.get("id")):
        return False
    if ("result" in value) == ("error" in value):
        return False
    if "error" not in value:
        return True
    error = value["error"]
    return (
        isinstance(error, Mapping)
        and isinstance(error.get("code"), int)
        and not isinstance(error.get("code"), bool)
        and isinstance(error.get("message"), str)
    )


def media_accepts(accept: str | None, *media_types: str) -> bool:
    """Return whether an Accept value permits any of *media_types*."""
    if not accept:
        return True
    normalized = {item.lower() for item in media_types}
    for item in accept.split(","):
        parts = [part.strip().lower() for part in item.split(";")]
        media_type = parts[0]
        quality = 1.0
        for parameter in parts[1:]:
            if parameter.startswith("q="):
                try:
                    quality = float(parameter[2:])
                except ValueError:
                    quality = 0.0
        if quality <= 0:
            continue
        if media_type == "*/*":
            return True
        major, _, minor = media_type.partition("/")
        if minor == "*" and any(candidate.startswith(f"{major}/") for candidate in normalized):
            return True
        if media_type in normalized:
            return True
    return False


def media_accepts_json(accept: str | None) -> bool:
    """Return whether an Accept value permits an application/json response."""
    return media_accepts(accept, "application/json")


def media_accepts_event_stream(accept: str | None) -> bool:
    """Return whether an Accept value permits a text/event-stream response."""
    return media_accepts(accept, "text/event-stream")


def content_type_is_json(content_type: str | None) -> bool:
    if not content_type:
        return False
    return content_type.split(";", 1)[0].strip().lower() == "application/json"


def split_request_target(target: str):
    return urlsplit(target)


def request_target_path(target: str) -> str:
    return split_request_target(target).path or "/"


def has_ambiguous_singleton_values(headers: Mapping[str, str]) -> bool:
    """Reject comma-joined values for headers that cannot be safely combined."""
    comma_forbidden = {
        "host", "authorization", "origin", "mcp-protocol-version", "mcp-session-id", "content-length",
    }
    return any("," in headers.get(name, "") for name in comma_forbidden)


def has_singleton_header_violations(
    header_counts: Mapping[str, int],
    *,
    http_version: str,
) -> bool:
    for name in SINGLETON_HTTP_HEADERS:
        count = header_counts.get(name, 0)
        if name == "host":
            if http_version == "HTTP/1.1":
                if count != 1:
                    return True
            elif count > 1:
                return True
        elif count > 1:
            return True
    return False


def origin_is_allowed(
    origin: str | None,
    allowed_origins: list[str] | tuple[str, ...] = (),
    *,
    local_bind: bool = True,
    request_authority: str | None = None,
) -> bool:
    """Validate an Origin exactly, including the current HTTP authority when known."""
    if not origin:
        return False
    parsed = urlparse(origin)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.path or parsed.params or parsed.query or parsed.fragment:
        return False
    try:
        _ = parsed.port
    except ValueError:
        return False
    if origin in allowed_origins:
        return True
    if request_authority and origin == f"http://{request_authority}":
        return True
    if allowed_origins or not local_bind:
        return False
    return parsed.hostname.lower() in {"127.0.0.1", "localhost", "::1"}


def http_status_line(status: int) -> str:
    try:
        phrase = HTTPStatus(status).phrase
    except ValueError:
        phrase = ""
    return f"{status} {phrase}".rstrip()


def validate_http_response(response: Any, *, max_bytes: int) -> MCPHTTPResponse | None:
    if not isinstance(response, MCPHTTPResponse):
        return None
    if isinstance(response.status, bool) or not isinstance(response.status, int) or not 100 <= response.status <= 599:
        return None
    if not isinstance(response.body, bytes):
        return None
    total_bytes = len(response.body)
    if response.content_type is not None:
        if not isinstance(response.content_type, str) or "\r" in response.content_type or "\n" in response.content_type:
            return None
        total_bytes += len("Content-Type") + len(response.content_type)
    for header in response.headers:
        if not isinstance(header, tuple) or len(header) != 2:
            return None
        name, value = header
        if not isinstance(name, str) or not isinstance(value, str):
            return None
        if "\r" in name or "\n" in name or "\r" in value or "\n" in value:
            return None
        total_bytes += len(name) + len(value)
    if total_bytes > max_bytes:
        return None
    return response


class SSEEventStore:
    """Bounded replay buffer for one Streamable HTTP session's GET stream.

    Each stored event gets the ID ``<stream>.<sequence>``. The random stream
    part ties an ID to this session's stream, so an ID from another session or
    an earlier server process never selects events here. The store keeps at
    most ``max_events`` events and ``max_bytes`` of encoded events, and drops
    events older than ``ttl_seconds``. It is not thread-safe; callers hold the
    session lock.
    """

    __slots__ = ("stream_id", "max_events", "max_bytes", "ttl_seconds", "_events", "_bytes", "_next", "_dropped_through")

    def __init__(self, *, max_events: int, max_bytes: int, ttl_seconds: float) -> None:
        if max_events < 1 or max_bytes < 1 or ttl_seconds <= 0:
            raise ValueError("SSE event store limits must be positive")
        self.stream_id = token_hex(8)
        self.max_events = max_events
        self.max_bytes = max_bytes
        self.ttl_seconds = ttl_seconds
        self._events: deque[tuple[int, float, bytes]] = deque()
        self._bytes = 0
        self._next = 1
        self._dropped_through = 0

    def __len__(self) -> int:
        return len(self._events)

    @property
    def last_event_id(self) -> str:
        return f"{self.stream_id}.{self._next - 1}"

    def append(self, payload_text: str, now: float) -> bytes:
        """Store a JSON-RPC message and return its encoded SSE event."""
        sequence = self._next
        self._next += 1
        event = f"id: {self.stream_id}.{sequence}\nevent: message\ndata: {payload_text}\n\n".encode()
        self._events.append((sequence, now, event))
        self._bytes += len(event)
        self._trim(now)
        return event

    def _drop_oldest(self) -> None:
        sequence, _created, event = self._events.popleft()
        self._bytes -= len(event)
        self._dropped_through = sequence

    def _trim(self, now: float) -> None:
        while self._events and (len(self._events) > self.max_events or self._bytes > self.max_bytes):
            self._drop_oldest()
        cutoff = now - self.ttl_seconds
        while self._events and self._events[0][1] < cutoff:
            self._drop_oldest()

    def replay_after(self, last_event_id: str, now: float) -> tuple[list[bytes], bool] | None:
        """Return events after *last_event_id* and whether some were lost.

        Returns ``None`` when the ID does not belong to this stream, so the
        caller starts a fresh stream without replaying anything.
        """
        stream_id, separator, sequence_text = last_event_id.strip().rpartition(".")
        if not separator or stream_id != self.stream_id or not sequence_text.isdigit():
            return None
        sequence = int(sequence_text)
        if sequence >= self._next:
            return None
        self._trim(now)
        lost = sequence < self._dropped_through
        return [event for event_sequence, _created, event in self._events if event_sequence > sequence], lost

    def priming_event(self, retry_ms: int | None) -> bytes:
        """Return the event that tells a 2025-11-25 client where to resume."""
        retry = f"retry: {retry_ms}\n" if retry_ms else ""
        return f"id: {self.last_event_id}\n{retry}data: \n\n".encode()


# ==== Elicitation (form mode, 2025-06-18+) ====

ELICITATION_MIN_VERSION = "2025-06-18"
_ELICITATION_ACTIONS = frozenset({"accept", "decline", "cancel"})
_ELICITATION_PROPERTY_KEYS = {
    "string": {"type", "title", "description", "minLength", "maxLength", "pattern", "format", "default", "enum", "enumNames", "oneOf"},
    "number": {"type", "title", "description", "minimum", "maximum", "default"},
    "integer": {"type", "title", "description", "minimum", "maximum", "default"},
    "boolean": {"type", "title", "description", "default"},
    "array": {"type", "title", "description", "minItems", "maxItems", "items", "default"},
}


class ElicitationError(RuntimeError):
    """An elicitation request failed, timed out or got an invalid reply."""


class ElicitationUnsupported(ElicitationError):
    """The current client or transport cannot answer elicitation requests."""


@dataclass(frozen=True, slots=True)
class ElicitationResult:
    """The user's answer to an elicitation: ``accept``, ``decline`` or ``cancel``."""

    action: str
    content: dict[str, Any] | None = None

    @property
    def accepted(self) -> bool:
        return self.action == "accept"


def client_supports_form_elicitation(capabilities: Any, protocol_version: str | None) -> bool:
    """Return whether a client declared form-mode elicitation for this revision.

    An empty ``elicitation`` object means form mode (2025-06-18 behaviour);
    from 2025-11-25 a client may instead list ``form`` and/or ``url``.
    """
    if not protocol_version_at_least(protocol_version, ELICITATION_MIN_VERSION):
        return False
    elicitation = capabilities.get("elicitation") if isinstance(capabilities, Mapping) else None
    if not isinstance(elicitation, Mapping):
        return False
    return not elicitation or "form" in elicitation


def _enum_values(schema: Mapping[str, Any], key: str) -> list[Any] | None:
    options = schema.get(key)
    if options is None:
        return None
    if not isinstance(options, list) or not options:
        raise ValueError(f"'{key}' must be a non-empty list")
    if key in ("oneOf", "anyOf"):
        if not all(isinstance(option, Mapping) and isinstance(option.get("const"), str) for option in options):
            raise ValueError(f"'{key}' options must be objects with a string 'const'")
        return [option["const"] for option in options]
    if not all(isinstance(option, str) for option in options):
        raise ValueError(f"'{key}' values must be strings")
    return list(options)


def validate_elicitation_schema(schema: Any) -> dict[str, Any]:
    """Check *schema* is a form-mode ``requestedSchema``: a flat object of primitives.

    Allowed properties are strings (optionally enums), numbers, integers,
    booleans and multi-select arrays of string enums. Raises ``ValueError``.
    """
    if not isinstance(schema, Mapping) or schema.get("type") != "object":
        raise ValueError("requestedSchema must be an object schema")
    properties = schema.get("properties")
    if not isinstance(properties, Mapping) or not properties:
        raise ValueError("requestedSchema must define at least one property")
    for name, prop in properties.items():
        if not isinstance(name, str) or not isinstance(prop, Mapping):
            raise ValueError("requestedSchema properties must be named objects")
        kind = prop.get("type")
        allowed = _ELICITATION_PROPERTY_KEYS.get(kind) if isinstance(kind, str) else None
        if allowed is None:
            raise ValueError(f"property {name!r}: type must be string, number, integer, boolean or array")
        extra = set(prop) - allowed
        if extra:
            raise ValueError(f"property {name!r}: unsupported keywords {sorted(extra)}")
        try:
            if kind == "string":
                _enum_values(prop, "enum")
                _enum_values(prop, "oneOf")
            elif kind == "array":
                items = prop.get("items")
                if not isinstance(items, Mapping) or (_enum_values(items, "enum") is None and _enum_values(items, "anyOf") is None):
                    raise ValueError("arrays must be multi-select enums ('items' with 'enum' or 'anyOf')")
        except ValueError as exc:
            raise ValueError(f"property {name!r}: {exc}") from None
    required = schema.get("required", [])
    if not isinstance(required, list) or not all(isinstance(item, str) and item in properties for item in required):
        raise ValueError("requestedSchema 'required' must list defined properties")
    return {key: value for key, value in schema.items() if key in ("type", "properties", "required", "title", "description", "$schema")}


def _check_elicited_value(name: str, value: Any, prop: Mapping[str, Any]) -> None:
    kind = prop["type"]
    if kind == "string":
        if not isinstance(value, str):
            raise ElicitationError(f"{name} must be a string")
        choices = _enum_values(prop, "enum") or _enum_values(prop, "oneOf")
        if choices is not None and value not in choices:
            raise ElicitationError(f"{name} must be one of the offered options")
        if len(value) < prop.get("minLength", 0) or ("maxLength" in prop and len(value) > prop["maxLength"]):
            raise ElicitationError(f"{name} has the wrong length")
    elif kind == "boolean":
        if not isinstance(value, bool):
            raise ElicitationError(f"{name} must be a boolean")
    elif kind in ("number", "integer"):
        valid = isinstance(value, int) if kind == "integer" else isinstance(value, (int, float))
        if isinstance(value, bool) or not valid:
            raise ElicitationError(f"{name} must be a {kind}")
        if ("minimum" in prop and value < prop["minimum"]) or ("maximum" in prop and value > prop["maximum"]):
            raise ElicitationError(f"{name} is out of range")
    else:
        items = prop["items"]
        choices = _enum_values(items, "enum") or _enum_values(items, "anyOf") or []
        if not isinstance(value, list) or not all(item in choices for item in value):
            raise ElicitationError(f"{name} must list offered options")
        if len(value) < prop.get("minItems", 0) or ("maxItems" in prop and len(value) > prop["maxItems"]):
            raise ElicitationError(f"{name} has the wrong number of selections")


def parse_elicitation_response(message: Mapping[str, Any], schema: Mapping[str, Any]) -> ElicitationResult:
    """Turn the client's JSON-RPC response into an :class:`ElicitationResult`.

    Accepted content is checked against *schema* (``pattern`` and ``format``
    are left to the tool). Raises :class:`ElicitationError` otherwise.
    """
    if "error" in message:
        error = message["error"] if isinstance(message["error"], Mapping) else {}
        raise ElicitationError(f"client rejected the elicitation request ({error.get('code')}: {error.get('message')})")
    result = message.get("result")
    if not isinstance(result, Mapping) or result.get("action") not in _ELICITATION_ACTIONS:
        raise ElicitationError("client sent an invalid elicitation result")
    if result["action"] != "accept":
        return ElicitationResult(result["action"])
    content = result.get("content", {})
    if not isinstance(content, Mapping):
        raise ElicitationError("accepted elicitation content must be an object")
    properties = schema["properties"]
    unknown = set(content) - set(properties)
    if unknown:
        raise ElicitationError(f"unexpected fields: {sorted(unknown)}")
    missing = [name for name in schema.get("required", []) if name not in content]
    if missing:
        raise ElicitationError(f"missing required fields: {missing}")
    for name, value in content.items():
        _check_elicited_value(name, value, properties[name])
    return ElicitationResult("accept", dict(content))


def elicitation_request(request_id: str, message: str, schema: Mapping[str, Any], protocol_version: str | None) -> dict[str, Any]:
    params: dict[str, Any] = {"message": message, "requestedSchema": dict(schema)}
    if protocol_version_at_least(protocol_version, "2025-11-25"):
        params["mode"] = "form"
    return {"jsonrpc": "2.0", "id": request_id, "method": "elicitation/create", "params": params}
