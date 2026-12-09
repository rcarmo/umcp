# Changelog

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
