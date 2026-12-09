#!/usr/bin/env python3
"""API-key authentication for umcp HTTP transports.

Clients send a key in the standard MCP HTTP header::

    Authorization: Bearer <key>

Keys live in a YAML or JSON file. Each entry names a client and holds one
credential: a SHA-256 hash (``hash``), an environment variable (``key_env``)
or, for tests only, a plaintext ``key``::

    keys:
      laptop:
        hash: sha256:3f1c...          # umcp-auth generate
        roles: [admin]
      grafana:
        hash: sha256:9a0b...
        tools: ["get_*", "list_*"]    # fnmatch patterns; default "*"
        expires: 2027-01-01
      ci:
        key_env: UMCP_CI_KEY
        enabled: false

Generated keys carry 256 bits of entropy, so a fast unsalted SHA-256 is the
appropriate hash: it lets the server look a key up in constant time without a
slow password KDF on every request. Do not put human-chosen passwords here.

The file is re-read when its modification time or size changes, so keys can be
added or revoked without a restart. If a reload fails, every request is denied
until the file is fixed. Raw TCP carries no headers, so the mixin refuses that
transport; stdio is a local pipe and is not authenticated.

Usage::

    class MyServer(APIKeyAuthMixin, MCPServer):
        ...

    MyServer(auth_keys="keys.yaml").run(["--http", "--port", "8000"])
    # or: python my_server.py --http --port 8000 --auth-keys keys.yaml
    # or: UMCP_AUTH_KEYS=keys.yaml python my_server.py --http --port 8000
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from umcp_shared import MCPPrincipal

__all__ = [
    "APIKeyAuthMixin",
    "APIKeyConfigError",
    "APIKeyEntry",
    "APIKeyStore",
    "generate_key",
    "hash_key",
    "main",
]

KEY_PREFIX = "umcp_"
HASH_PREFIX = "sha256:"
ENV_VAR = "UMCP_AUTH_KEYS"
_HASH_RE = re.compile(r"sha256:[0-9a-f]{64}")
_NAME_RE = re.compile(r"[A-Za-z0-9_.@-]{1,128}")
_ENTRY_FIELDS = frozenset({"hash", "key", "key_env", "roles", "tools", "expires", "enabled"})

logger = logging.getLogger("umcp.auth")


class APIKeyConfigError(ValueError):
    """Raised when a key file is invalid. Messages never contain key material."""


def generate_key() -> str:
    """Return a new random API key with 256 bits of entropy."""
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    """Return the ``sha256:<hex>`` digest stored in key files."""
    return HASH_PREFIX + hashlib.sha256(key.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class APIKeyEntry:
    name: str
    digest: str
    roles: tuple[str, ...] = ()
    tools: tuple[str, ...] = ("*",)
    expires: datetime | None = None

    def expired(self, now: datetime) -> bool:
        return self.expires is not None and now >= self.expires

    def allows_tool(self, tool_name: str | None) -> bool:
        if "*" in self.tools:
            return True
        return tool_name is not None and any(fnmatchcase(tool_name, pattern) for pattern in self.tools)

    def principal(self) -> MCPPrincipal:
        return MCPPrincipal(name=self.name, roles=self.roles, metadata={"auth": "api-key"})


def _read_document(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json" or text.lstrip().startswith("{"):
        return json.loads(text)
    try:
        import yaml  # type: ignore[import-not-found]
    except ImportError as exc:
        raise APIKeyConfigError(f"{path} looks like YAML; install PyYAML (pip install 'umcp[yaml]')") from exc
    return yaml.safe_load(text)


def _string_list(value: Any, label: str) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise APIKeyConfigError(f"{label} must be a string or a list of non-empty strings")
    return tuple(value)


def _parse_expiry(value: Any, label: str) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day)
    elif isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise APIKeyConfigError(f"{label} must be an ISO 8601 date or datetime") from exc
    else:
        raise APIKeyConfigError(f"{label} must be an ISO 8601 date or datetime")
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _entry_digest(name: str, entry: Mapping[str, Any], environ: Mapping[str, str]) -> str:
    sources = [field for field in ("hash", "key", "key_env") if field in entry]
    if len(sources) != 1:
        raise APIKeyConfigError(f"key {name}: set exactly one of hash, key or key_env")
    source = sources[0]
    if source == "hash":
        digest = entry["hash"]
        if not isinstance(digest, str) or not _HASH_RE.fullmatch(digest.lower()):
            raise APIKeyConfigError(f"key {name}: hash must look like sha256:<64 hex digits>")
        return digest.lower()
    if source == "key_env":
        variable = entry["key_env"]
        if not isinstance(variable, str) or not variable:
            raise APIKeyConfigError(f"key {name}: key_env must name an environment variable")
        if not environ.get(variable):
            raise APIKeyConfigError(f"key {name}: environment variable {variable} is not set")
        return hash_key(environ[variable])
    plaintext = entry["key"]
    if not isinstance(plaintext, str) or not plaintext:
        raise APIKeyConfigError(f"key {name}: key must be a non-empty string")
    logger.warning("API key %s is stored in plaintext; use a sha256 hash outside tests", name)
    return hash_key(plaintext)


def parse_key_config(document: Any, environ: Mapping[str, str] | None = None) -> dict[str, APIKeyEntry]:
    """Validate a key document and return enabled entries indexed by digest."""
    environ = os.environ if environ is None else environ
    if not isinstance(document, Mapping):
        raise APIKeyConfigError("key file must be a mapping with a 'keys' field")
    unknown = sorted(set(document) - {"keys"})
    if unknown:
        raise APIKeyConfigError("key file has unrecognized field(s): " + ", ".join(map(str, unknown)))
    keys = document.get("keys")
    if not isinstance(keys, Mapping):
        raise APIKeyConfigError("'keys' must be a mapping of client name to key entry")
    by_digest: dict[str, APIKeyEntry] = {}
    for name, entry in keys.items():
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
            raise APIKeyConfigError(f"key name {name!r} must match {_NAME_RE.pattern}")
        if not isinstance(entry, Mapping):
            raise APIKeyConfigError(f"key {name} must be a mapping")
        unknown = sorted(set(entry) - _ENTRY_FIELDS)
        if unknown:
            raise APIKeyConfigError(f"key {name} has unrecognized field(s): " + ", ".join(map(str, unknown)))
        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            raise APIKeyConfigError(f"key {name}: enabled must be true or false")
        if not enabled:
            continue
        digest = _entry_digest(name, entry, environ)
        if digest in by_digest:
            raise APIKeyConfigError(f"keys {by_digest[digest].name} and {name} use the same key")
        by_digest[digest] = APIKeyEntry(
            name=name,
            digest=digest,
            roles=_string_list(entry.get("roles", []), f"key {name}.roles"),
            tools=_string_list(entry.get("tools", ["*"]), f"key {name}.tools"),
            expires=_parse_expiry(entry.get("expires"), f"key {name}.expires"),
        )
    return by_digest


class APIKeyStore:
    """Thread-safe key lookup that reloads its file when it changes."""

    def __init__(self, source: str | os.PathLike[str] | Mapping[str, Any]):
        self._lock = threading.Lock()
        self._path: Path | None = None
        self._stamp: tuple[int, int] | None = None
        self._failed = False
        if isinstance(source, Mapping):
            self._set_entries(parse_key_config(source))
        else:
            self._path = Path(source).expanduser().resolve()
            self._stamp = self._file_stamp()
            self._set_entries(parse_key_config(_read_document(self._path)))
        if not self._entries:
            logger.warning("API key store has no enabled keys; all requests will be rejected")

    def _set_entries(self, entries: dict[str, APIKeyEntry]) -> None:
        self._entries = entries
        self._by_name = {entry.name: entry for entry in entries.values()}

    def _file_stamp(self) -> tuple[int, int] | None:
        assert self._path is not None
        try:
            stat = self._path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def _refresh(self) -> None:
        if self._path is None:
            return
        stamp = self._file_stamp()
        if stamp == self._stamp:
            return
        self._stamp = stamp
        try:
            if stamp is None:
                raise APIKeyConfigError(f"{self._path} is missing")
            self._set_entries(parse_key_config(_read_document(self._path)))
        except Exception as exc:  # noqa: BLE001 - any failure must fail closed
            self._set_entries({})
            self._failed = True
            logger.error("Reloading API keys from %s failed; rejecting all keys: %s", self._path, exc)
            return
        if self._failed:
            logger.warning("API keys reloaded from %s", self._path)
        self._failed = False
        logger.info("Loaded %d API key(s) from %s", len(self._entries), self._path)

    def lookup(self, presented: str, *, now: datetime | None = None) -> APIKeyEntry | None:
        """Return the active entry for *presented*, or ``None``."""
        digest = hash_key(presented)
        with self._lock:
            self._refresh()
            entry = self._entries.get(digest)
        if entry is None or entry.expired(now or datetime.now(timezone.utc)):
            return None
        return entry

    def entry_for(self, name: str) -> APIKeyEntry | None:
        with self._lock:
            return self._by_name.get(name)


def bearer_token(headers: Mapping[str, str]) -> str | None:
    """Return the credential from an ``Authorization: Bearer`` header."""
    value = headers.get("authorization")
    if not value:
        return None
    scheme, _, token = value.strip().partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token or " " in token:
        return None
    return token


def _pop_auth_args(args: list[str] | None) -> tuple[list[str], str | None]:
    remaining = list(sys.argv[1:] if args is None else args)
    source = None
    while "--auth-keys" in remaining:
        index = remaining.index("--auth-keys")
        if index + 1 >= len(remaining):
            raise ValueError("--auth-keys requires a file path")
        source = remaining[index + 1]
        del remaining[index:index + 2]
    return remaining, source


class APIKeyAuthMixin:
    """Authenticate HTTP and SSE requests with keys from a YAML/JSON file.

    Place before :class:`umcp.MCPServer` or :class:`aioumcp.AsyncMCPServer`
    in the base list. The key source is, in order: the ``auth_keys``
    argument, ``--auth-keys`` on the command line, the ``auth_keys_file``
    class attribute and the ``UMCP_AUTH_KEYS`` environment variable. Without
    a source every request is rejected.
    """

    auth_keys_file: str | None = None

    def __init__(self, *args: Any, auth_keys: str | os.PathLike[str] | Mapping[str, Any] | None = None, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._api_keys: APIKeyStore | None = None
        source = auth_keys or self.auth_keys_file or os.environ.get(ENV_VAR)
        if source:
            self.load_api_keys(source)

    def load_api_keys(self, source: str | os.PathLike[str] | Mapping[str, Any]) -> None:
        """Replace the key store. Raises :class:`APIKeyConfigError` on invalid input."""
        self._api_keys = APIKeyStore(source)

    def authenticate_request(self, *, method: str, path: str, headers: Mapping[str, str], peer: str | None = None) -> MCPPrincipal | None:
        store = self._api_keys
        token = bearer_token(headers)
        if store is None or token is None:
            return None
        entry = store.lookup(token)
        if entry is None:
            self.logger.warning("Rejected API key from %s", peer or "unknown peer")
            return None
        return entry.principal()

    def authorize_request(self, principal: MCPPrincipal | None, *, rpc_method: str | None, tool_name: str | None) -> bool:
        if principal is None or self._api_keys is None:
            return False
        if rpc_method != "tools/call":
            return True
        entry = self._api_keys.entry_for(principal.name)
        return entry is not None and entry.allows_tool(tool_name)

    def run_socket(self, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("API-key authentication needs HTTP headers; use --http or --sse instead of --tcp")

    async def run_socket_async(self, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("API-key authentication needs HTTP headers; use --http or --sse instead of --tcp")

    def _configure_from_args(self, args: list[str] | None) -> list[str]:
        remaining, source = _pop_auth_args(args)
        if source:
            self.load_api_keys(source)
        if self._api_keys is None and any(arg in ("--port", "-p") for arg in remaining) and not getattr(self, "_api_key_warned", False):
            self._api_key_warned = True
            self.logger.warning("No API key file configured (--auth-keys or %s); all HTTP requests will be rejected", ENV_VAR)
        return remaining

    def run(self, args: list[str] | None = None) -> None:
        super().run(self._configure_from_args(args))  # type: ignore[misc]

    async def run_async(self, args: list[str] | None = None) -> None:
        await super().run_async(self._configure_from_args(args))  # type: ignore[misc]


def main(argv: list[str] | None = None) -> int:
    """``umcp-auth`` helper: create keys and their stored hashes."""
    import argparse

    parser = argparse.ArgumentParser(prog="umcp-auth", description="Create API keys for umcp key files.")
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("generate", help="Print a new key and the config entry holding its hash.")
    generate.add_argument("name", help="Client name used as the MCP principal.")
    commands.add_parser("hash", help="Read a key from stdin and print its sha256 hash.")
    args = parser.parse_args(argv)

    if args.command == "generate":
        if not _NAME_RE.fullmatch(args.name):
            parser.error(f"name must match {_NAME_RE.pattern}")
        key = generate_key()
        print(f"# Give this key to the client; it is not stored anywhere:\n# {key}")
        print(f"keys:\n  {args.name}:\n    hash: {hash_key(key)}")
        return 0
    key = sys.stdin.readline().strip()
    if not key:
        parser.error("no key on stdin")
    print(hash_key(key))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
