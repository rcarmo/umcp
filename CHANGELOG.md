# Changelog

## 0.4.0 - 2026-12-12

This release adds MCP revisions 2025-06-18 and 2025-11-25 to both servers and checks them against the official SDK clients.

* Negotiate `2025-11-25` and `2025-06-18` as well as `2025-03-26` and `2024-11-05`. Unknown proposals get `2025-11-25`. On Streamable HTTP, a request without `MCP-Protocol-Version` uses the session's version, or `2025-03-26` without a session.
* Add `MCPToolResult`, `text_content()` and `resource_link()` for explicit tool results. Resource links are sent as text to clients older than 2025-06-18.
* Add `title` and `icons` to tool, prompt, resource and template registration, and `server_title`, `server_description`, `server_website_url` and `server_icons` to `serverInfo`.
* Answer `ping`.
* Add Streamable HTTP stream resumption. GET-stream events carry IDs and are kept in a bounded per-session store; a client that reconnects with `Last-Event-ID` gets the events it missed. On 2025-11-25 the stream opens with a priming event. Replay is isolated by session and principal.
* Add form-mode elicitation with `can_elicit()` and `elicit()` (awaited on `AsyncMCPServer`) over stdio and Streamable HTTP. It is used only when the client declared the capability on 2025-06-18 or later. Schemas and replies are validated, and timeouts and cancellation withdraw the request.
* Add `umcp_auth.OAuthResourceMixin`, an OAuth 2.1 resource server for tokens from an external authorization server. It serves RFC 9728 protected resource metadata, adds `resource_metadata` to `401` challenges, checks audience, expiry and scopes, and answers missing scopes with `403 insufficient_scope`. `IntrospectionTokenVerifier` validates tokens by RFC 7662 introspection. API keys keep working alongside it.
* Add `make conformance`, which runs the official Python (`mcp` 2.3.0) and TypeScript (`@modelcontextprotocol/sdk` 1.32.2) clients against both servers over stdio and Streamable HTTP for each revision.
* Add `docs/MCP_2026_07_28.md` and language-neutral fixtures for the 2026-07-28 revision. That revision is not advertised.
* Fix the async server on Python 3.10: `asyncio.wait_for` timeouts were not caught, so idle Streamable HTTP event streams closed instead of sending keepalives, and stalled connections were not dropped cleanly.
* Fix a ~40 ms stall on every sync HTTP, SSE and TCP response by setting `TCP_NODELAY`; sequential Streamable HTTP requests drop from about 45 ms to under 1 ms.
* Discover `tool_*`, `prompt_*` and `resource_*` methods by prefix instead of `inspect.getmembers()`, so unrelated properties are never evaluated and discovery is faster.
* Skip the YAML hub test when PyYAML is missing, and install PyYAML in CI; this was the only CI failure since 0.3.1.
* Remove asyncio deprecation warnings (`get_event_loop()`, `asyncio.iscoroutinefunction`). Tests now treat deprecation warnings from every runtime module as errors.

### Compatibility changes

* An unknown tool or prompt name returns JSON-RPC `-32602` instead of `-32601`.
* On 2025-11-25, tool failures, including invalid arguments, return a result with `isError: true` instead of a JSON-RPC error. Older revisions are unchanged.
* A tool whose return type is not an object, such as `int` or `list[str]`, advertises an object `outputSchema` and sends `structuredContent` as `{"result": value}`, as MCP requires.
* Notifications, including unknown ones, never get a response.

## 0.3.2 - 2026-12-09

* Add `umcp_auth.APIKeyAuthMixin`: API-key authentication for Streamable HTTP and SSE using the standard `Authorization: Bearer` header. Keys come from a YAML/JSON file as SHA-256 hashes, environment variables or plaintext (tests), with per-key roles, tool allow-lists and expiry.
* Reload the key file when it changes. An invalid or missing file rejects every key; raw TCP is refused because it cannot carry a key.
* Add the `umcp-auth` command to generate keys and hash existing ones.
* Add `auth_keys` and per-adapter `keys` to the OpenAPI adapter hub, and `--auth-keys` to `umcp-openapi` for both `--config` and `--spec`. Per-adapter `mcp_token` keeps working alongside keys; key principals are scoped per mount.

## 0.3.1 - 2026-12-08

* Add a YAML/JSON adapter hub for mounting independent OpenAPI servers on paths such as `/proxmox/mcp` and `/portainer/mcp`.
* Add per-adapter upstream access-token injection and inbound MCP Bearer-token authentication.
* Pass the Streamable HTTP request path through sync and async request contexts, preserving adapter isolation for state and sessions.
* Add `--config` to `umcp-openapi`, plus an example Proxmox/Portainer adapter configuration.

## 0.3.0 - 2026-12-08

This release adds API schema-to-MCP generation for HTTP services.

* Add `OpenAPIMCPServer` and `AsyncOpenAPIMCPServer` for OpenAPI 3.x and Swagger 2.0 documents.
* Resolve local and external `$ref` values, including multi-file YAML specifications.
* Use progressive tool disclosure by default, with bounded LRU exposure and explicit full-disclosure mode.
* Generate API overview, tag and operation prompts from the loaded specification.
* Build operation search vocabulary and ranking from schema names, summaries, tags, paths and descriptions.
* Add strict argument-name mapping, JSON Schema validation, indexed parameter expansion, request-size limits and redirect hardening.
* Add the `umcp_apidoc` converter for Proxmox-style `apidoc.js` trees.
* Add runnable Proxmox VE and Portainer examples.
* Add the `umcp-openapi` console command and optional `yaml` dependency.
* Ship release documentation, examples and tests in the source distribution.
* Route project caches and test scratch through a validated project-owned temporary root.

The standard `umcp` runtime stays dependency-free. YAML support requires `pip install 'umcp[yaml]'`.

## 0.2.2

* Keep Streamable HTTP sessions bound to the authenticated principal and negotiated protocol version.
* Harden persistent HTTP fixture handling and related subprocess tests.
