# OpenAPI as an MCP service

`umcp_openapi.py` was introduced in umcp 0.3.0. It generates an MCP server from an OpenAPI 3 or Swagger 2 document. Tools, prompts and search terms come from the document loaded at start-up. The standard library is enough for JSON specifications; install `umcp[yaml]` to load YAML.

The default is progressive tool disclosure. `tools/list` starts with five discovery tools instead of publishing hundreds of HTTP operations:

* `search_operations` finds operations by name, summary, tag, path and description.
* `describe_operation` returns the complete argument and response schemas, then exposes the operation tool by default.
* `expose_operations` adds a chosen set of operations explicitly.
* `call_operation` calls an operation without waiting for it to appear in `tools/list`.
* `list_operation_tags` lists the API areas and their operation counts.

`OpenAPIMCPServer` is synchronous. `AsyncOpenAPIMCPServer` has the same API, but runs each `urllib` request in a worker thread so upstream latency does not block the event loop.

## Run a server

```bash
python -m umcp_openapi \
  --spec https://example.test/openapi.yaml \
  --base-url https://example.test \
  --bearer-env API_BEARER_TOKEN
```

Secrets are read from environment variables. They are not accepted directly on the command line:

```bash
umcp-openapi --spec openapi.json \
  --header-env 'X-API-Key=PORTAINER_TOKEN' \
  --query-env 'access_token=API_QUERY_TOKEN'
```

Relevant options:

| Option | Effect |
| --- | --- |
| `--disclosure progressive` | Publish the five discovery tools and disclose operations on demand. This is the default. |
| `--disclosure all` | Publish all selected operations in `tools/list`. |
| `--read-only` | Include GET, HEAD and OPTIONS operations only. |
| `--tag TAG`, `--exclude-tag TAG` | Filter operations by tags from the schema. |
| `--max-exposed N` | Keep at most N progressively disclosed operation tools; the least recently used leave `tools/list`. |
| `--no-prompts` | Disable generated prompts. |
| `--insecure`, `--ca-file FILE` | Configure upstream TLS verification. |
| `--converter MODULE:FUNCTION` | Convert another parsed JSON/YAML format to OpenAPI 3. |
| `--async` | Use `AsyncOpenAPIMCPServer`. |

Other arguments, including `--http`, `--port`, `--sse`, `--tcp`, `--host` and `--endpoint`, pass through to `MCPServer.run()`.

## Mount several adapters on one HTTP port

Pass `--config` instead of `--spec` to run a Streamable HTTP adapter hub. Each adapter owns its tools, prompts, disclosure state and MCP session identity. The URL path selects it:

```bash
umcp-openapi --config adapters.yaml --http --port 8000
```

A client connects to `http://127.0.0.1:8000/proxmox/mcp` or
`http://127.0.0.1:8000/portainer/mcp`; requests to unknown paths return the
normal transport error. The hub requires `--http` and does not multiplex the
legacy SSE, TCP or stdio transports.

```yaml
adapters:
  proxmox:
    path: /proxmox/mcp
    server: examples.proxmox_server:ProxmoxMCPServer
    mcp_token_env: MCP_PROXMOX_TOKEN
    options:
      host: ${PVE_HOST}
      token_id: ${PVE_TOKEN_ID}
      token_secret: ${PVE_TOKEN_SECRET}
      read_only: true

  portainer:
    path: /portainer/mcp
    server: examples.portainer_server:PortainerMCPServer
    mcp_token_env: MCP_PORTAINER_TOKEN
    options:
      url: ${PORTAINER_URL}
      api_key: ${PORTAINER_API_KEY}
      spec: ${PORTAINER_SPEC}
      read_only: true
```

`mcp_token` or `mcp_token_env` protects the mounted MCP endpoint. Clients send
that value as `Authorization: Bearer <token>`. Omitting it allows anonymous
access, so set it whenever the HTTP listener is reachable outside the host.

### API keys

For more than one client, use an API-key file instead of per-adapter tokens.
The format and the `umcp-auth` helper are described in [AUTH.md](AUTH.md).

```yaml
auth_keys: keys.yaml          # relative to this config file

adapters:
  proxmox:
    path: /proxmox/mcp
    keys: [laptop]            # optional: only these key names
    ...
  portainer:
    path: /portainer/mcp      # any enabled key
    ...
```

`umcp-openapi --auth-keys keys.yaml` overrides the `auth_keys` entry and also
works with `--spec`. With a key file loaded:

* An adapter without `keys` accepts any enabled key. It no longer accepts
  anonymous clients.
* An adapter with `keys` accepts only those names. `keys` needs a key file.
* An adapter's `mcp_token` still works alongside keys. It bypasses the
  `keys` list, so remove it from adapters you want to restrict.
* Each key's `tools` allow-list and expiry apply on every mount.
* The principal is `<key>@<adapter>`, so a session opened on one mount cannot
  be used on another.

A generic adapter uses `spec` directly and does not need a `server` class:

```yaml
adapters:
  inventory:
    path: /inventory/mcp
    spec: https://inventory.example/openapi.yaml
    base_url: https://inventory.example/api
    access_token_env: INVENTORY_API_KEY
    access_token_header: X-API-Key
    access_token_prefix: ""
    mcp_token_env: MCP_INVENTORY_TOKEN
    read_only: true
```

`access_token` or `access_token_env` injects a token into upstream API requests.
Set `access_token_header` when the API does not use `Authorization`, and set
`access_token_prefix: ""` for keys such as Portainer's `X-API-Key` tokens.
The default header and prefix are `Authorization` and `Bearer `. Direct
values and exact `${ENV_NAME}` or `$ENV_NAME` references are supported in
adapter options; missing environment variables stop configuration loading.
Tokens are not included in errors or MCP responses.

`enabled: false` disables an entry. Paths must be unique absolute URL paths;
the trailing slash is removed. Other operation settings (`disclosure`,
`read_only`, `tag` filters, TLS controls and response limits) can be placed at
the adapter level. Put custom server constructor arguments inside `options`.
See [`examples/adapters.yaml`](../examples/adapters.yaml) for a complete
Proxmox/Portainer template.

## Subclass the generated server

```python
from umcp_openapi import APIOperation, OpenAPIMCPServer


class ExampleMCPServer(OpenAPIMCPServer):
    def __init__(self, token: str):
        super().__init__(
            "https://api.example.test/openapi.json",
            base_url="https://api.example.test/v1",
            headers={"Authorization": f"Bearer {token}"},
            disclosure="progressive",
            read_only=True,
        )

    def transform_response(
        self, op: APIOperation, status: int, data: object
    ) -> object:
        if isinstance(data, dict) and set(data) == {"data"}:
            return data["data"]
        return data
```

The following hooks cover common API differences without changing the generated operation model:

* `serialize_scalar(value)` controls scalar encoding for paths, queries, headers and forms.
* `transform_response(op, status, data)` unwraps or reshapes a decoded successful response.
* `format_response(op, response)` controls the MCP text and structured result.
* `send_request(prepared)` replaces the HTTP transport when urllib is unsuitable.
* `get_instructions()` can add API-specific workflow guidance.
* `operation_filter(op)` filters operations before tool and prompt generation.

## Schema behaviour

Local and relative external `$ref` values resolve across multiple files. Cyclic schema references become a short recursive-reference placeholder, which prevents unbounded expansion. OpenAPI 3 `nullable` becomes a JSON Schema union. Swagger 2 body and `formData` parameters are normalised to request bodies.

An object request body with at most 150 properties is flattened into top-level tool arguments when it has no free-form additional properties. Larger or open bodies remain a single `body` argument. Wire names always stay in an internal `ArgumentBinding`; generated client argument names are safe and collision-free.

`describe_operation` returns full schemas. Schemas published by `tools/list` shorten descriptions after 300 characters to keep large APIs within practical context limits. Nested request schemas stop at depth 6. A `readOnly` property is omitted from request schemas and a `writeOnly` property is omitted from response schemas.

## Index-keyed parameters

Some HTTP APIs publish parameter families such as `net0`, `net1`, and so on as `net[n]`. A converter can express one client argument as:

```json
{
  "type": "object",
  "propertyNames": {"pattern": "^[0-9]+$"},
  "additionalProperties": {"type": "string"},
  "x-umcp-indexed": true
}
```

The caller supplies `{"net": {"0": "virtio", "1": "e1000"}}`. The request builder sends `net0=virtio` and `net1=e1000` in the query or form body. This expansion is generic; the core module has no API-specific names.

## Other schema formats

`--converter module:function` accepts a parsed Python value and must return an OpenAPI 3 mapping. `load_api_document()` runs it after parsing JSON, YAML or a JSON value assigned to a JavaScript variable. It does not execute JavaScript.

`umcp_apidoc.py` is a converter for the path-tree format used by Proxmox VE and related Proxmox API viewers. It derives methods, summaries, argument schemas, response schemas and tags from the supplied tree. The Proxmox-specific server settings live in [`examples/proxmox_server.py`](../examples/proxmox_server.py), outside the generic converter and server.

## Generated prompts

The server generates:

* `api_overview`, using the API title, description, operation count, tags and base URL;
* `tag_<tag>` for each active API tag;
* `use_<operation>` after an operation is disclosed, with its summary, arguments and state-change warning.

Describing or exposing an operation emits both `notifications/tools/list_changed` and `notifications/prompts/list_changed`.

## Proxmox VE example

`examples/proxmox_server.py` downloads the installed node's `apidoc.js`, converts it with `umcp_apidoc`, sends booleans as `1` or `0`, and unwraps the `data` envelope. Authentication uses `PVEAPIToken=USER@REALM!TOKENID=SECRET`.

```bash
PVE_HOST=pve.lan \
PVE_TOKEN_ID='root@pam!mcp' \
PVE_TOKEN_SECRET='...' \
python examples/proxmox_server.py --read-only --insecure
```

`--spec PATH` can use a cached `apidoc.js`. Otherwise the server reads it from `https://HOST:8006/pve-docs/api-viewer/apidoc.js`, which keeps tools aligned with that node's version.

## Portainer example

`examples/portainer_server.py` reads `/api/status`, chooses the matching CE or EE specification from `api-docs.portainer.io`, and resolves its external YAML references. Access tokens use the `X-API-Key` header from the Portainer specification.

```bash
PORTAINER_URL=portainer.lan \
PORTAINER_API_KEY='ptr_...' \
python examples/portainer_server.py --read-only --insecure
```

The published Portainer specification does not cover every Docker or Kubernetes request proxied below `/endpoints/{id}/docker` and `/endpoints/{id}/kubernetes`; those raw proxy routes are not generated.

## Request controls

The request builder rejects unknown and missing arguments, invalid path traversal segments, non-numeric indexed keys and header line breaks. Operator headers and fixed query parameters override operation arguments. Requests refuse cross-origin redirects and redirects after write methods, so urllib cannot forward an API credential to another origin.

Response reads and returned text have separate limits (`max_response_bytes` and `max_result_chars`). HTTP or network failures are MCP tool results with `isError: true`; invalid tool arguments are JSON-RPC `-32602` errors.

Set `read_only=True` or `--read-only` for inspection services. A `search_operations` call does not grant access to filtered-out write operations: both direct operation tools and `call_operation` use the same filtered operation map.

## Test commands

```bash
PROJECT_TMP_BASE=/path/to/project-temp make test
python -m pytest tests/test_openapi.py tests/test_openapi_async.py -q
```

The focused tests use a local threaded HTTP server. The parser tests cover OpenAPI 3, Swagger 2, external `$ref` files, recursive schema guards, the generic apidoc converter, generated prompts, LRU disclosure, sync/async parity, request encoding and redirect safety.
