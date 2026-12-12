# API-key authentication

`umcp_auth.APIKeyAuthMixin` adds static API keys to the Streamable HTTP and
legacy SSE transports. It suits servers on a LAN or behind a VPN, where an
OAuth authorization server would be more machinery than the job needs.

Clients send the key in the standard MCP HTTP header:

```
Authorization: Bearer umcp_...
```

Every MCP client that lets you set request headers can use it. A missing,
unknown, disabled or expired key gets `401` with `WWW-Authenticate: Bearer`.
A valid key calling a tool outside its allow-list gets `403`.

For clients that use OAuth, see [OAuth resource server](#oauth-resource-server).

## Add it to a server

Put the mixin before the server base class:

```python
from umcp import MCPServer
from umcp_auth import APIKeyAuthMixin


class HomeServer(APIKeyAuthMixin, MCPServer):
    def tool_lights(self, on: bool) -> str:
        """Switch the lights."""
        ...


if __name__ == "__main__":
    HomeServer().run()
```

It works the same way with `AsyncMCPServer` and with generated
`OpenAPIMCPServer` subclasses. `umcp-openapi --auth-keys keys.yaml` applies it
to a generated server or to an adapter hub; the hub can also restrict each
mounted adapter to named keys (see [OPENAPI.md](OPENAPI.md#api-keys)).

The key file comes from the first of these that is set:

1. `HomeServer(auth_keys="keys.yaml")`. This also accepts an in-memory mapping.
2. `--auth-keys keys.yaml` on the command line.
3. The `auth_keys_file` class attribute.
4. The `UMCP_AUTH_KEYS` environment variable.

```bash
python home_server.py --http --host 0.0.0.0 --port 8000 --auth-keys keys.yaml
```

With no key file, every HTTP request is rejected. The server does not fall
back to anonymous access.

## Key file

YAML needs `pip install 'umcp[yaml]'`. JSON works with the standard library.

```yaml
keys:
  laptop:
    hash: sha256:5f0c...      # from umcp-auth generate
    roles: [admin]

  grafana:
    hash: sha256:9a0b...
    tools: ["get_*", "list_*"]
    expires: 2027-01-01

  ci:
    key_env: UMCP_CI_KEY      # key read from the environment at load time

  test-client:
    key: not-a-real-secret    # plaintext: tests only, logs a warning
    enabled: false
```

The entry name becomes the MCP principal. It appears in logs and in
`get_request_context().principal`, and it owns any sessions the client creates.
Another key cannot reuse those sessions.

| Field | Meaning |
|---|---|
| `hash` | `sha256:<64 hex digits>` of the key. Use this in normal operation. |
| `key_env` | Environment variable holding the key. |
| `key` | Plaintext key, intended for tests. |
| `roles` | Strings copied to `MCPPrincipal.roles` for your own `authorize_request()` overrides. |
| `tools` | `fnmatch` patterns for callable tools. Default is `["*"]`; `[]` allows discovery but no tool calls. |
| `expires` | ISO 8601 date or datetime. Times without a timezone are UTC. |
| `enabled` | `false` keeps the entry in the file but rejects the key. |

Each entry needs exactly one of `hash`, `key_env` or `key`. Unknown fields,
duplicate keys and malformed hashes stop loading. Error messages never include
key material.

The `tools` list restricts `tools/call`. It does not hide tools from
`tools/list`; clients can still see what exists.

## Create keys

```bash
$ umcp-auth generate grafana
# Give this key to the client; it is not stored anywhere:
# umcp_Qm3...
keys:
  grafana:
    hash: sha256:9a0b...
```

Paste the `keys:` entry into the file and give the key to the client. To hash a
key you already have, run `umcp-auth hash` and send the key on stdin. Using
stdin keeps it out of shell history and process lists.

Generated keys hold 256 random bits, so plain SHA-256 is the right storage
format. The server can hash the presented key once and look it up directly.
A slow password KDF would add latency to every request without improving
security for random keys. Do not put human-chosen passwords in this file.

## Rotation and revocation

The server checks the file's modification time and size on each request. It
reloads the file when either changes, so you can add, disable or remove keys
without a restart. Open sessions that belong to a removed key stop working on
the next request.

If a reload fails because of a YAML error or a missing file, **all** keys are
rejected until the file is valid again. The server logs the error. A typo
during revocation therefore cannot leave the revoked key active.

To rotate a key without downtime, add the new entry under a second name, move
the client to the new key, then delete the old entry.

## Transports

| Transport | Behaviour |
|---|---|
| Streamable HTTP | Every request is authenticated, and sessions are bound to the key name. |
| Legacy SSE | Both the event stream and message posts are authenticated. |
| stdio | Not authenticated. The client launched the process. |
| Raw TCP | Refused. It has no headers to carry a key. |

Keys travel in plain text over HTTP. On an untrusted network, put the server
behind TLS, for example a reverse proxy, or keep it on a VPN.

## Custom policy

Override the hooks and call `super()` to layer your own rules on top of key
checks:

```python
class HomeServer(APIKeyAuthMixin, MCPServer):
    def authorize_request(self, principal, *, rpc_method, tool_name):
        if not super().authorize_request(principal, rpc_method=rpc_method, tool_name=tool_name):
            return False
        if tool_name == "reboot":
            return "admin" in principal.roles
        return True
```

## OAuth resource server

`umcp_auth.OAuthResourceMixin` lets a server accept access tokens from an
external OAuth 2.1 authorization server, such as Keycloak, Authentik or Entra
ID, as the MCP authorization specification describes. umcp only validates
tokens. It does not issue them, register clients or run a login flow; the MCP
client does that with the authorization server.

```python
from umcp import MCPServer
from umcp_auth import APIKeyAuthMixin, IntrospectionTokenVerifier, OAuthResourceMixin


class HomeServer(OAuthResourceMixin, APIKeyAuthMixin, MCPServer):
    ...


server = HomeServer(
    oauth_resource="https://mcp.example.net/mcp",
    oauth_authorization_servers=["https://auth.example.net/realms/home"],
    oauth_token_verifier=IntrospectionTokenVerifier(
        "https://auth.example.net/realms/home/protocol/openid-connect/token/introspect",
        client_id="mcp-server",
        client_secret_env="MCP_INTROSPECTION_SECRET",
    ),
    oauth_scopes_supported=["mcp:tools"],
    oauth_required_scopes=["mcp:tools"],
    auth_keys="keys.yaml",  # optional: API keys keep working
)
server.run(["--http", "--host", "0.0.0.0", "--port", "8000"])
```

The mixin does four things:

1. It serves [RFC 9728](https://www.rfc-editor.org/rfc/rfc9728) protected
   resource metadata at `GET /.well-known/oauth-protected-resource` and at the
   path-inserted form, `/.well-known/oauth-protected-resource/mcp` in this
   example. Clients use it to find the authorization server.
2. It answers a missing or invalid token with `401` and
   `WWW-Authenticate: Bearer resource_metadata="…", scope="…"`.
3. It checks each token with the verifier. The token's `aud` must contain
   `oauth_resource` or a value in `oauth_audiences`; `exp`, `nbf` and
   `active: false` are enforced. The principal name is `sub`, else `client_id`.
4. It answers a token without every `oauth_required_scopes` entry with `403`
   and `error="insufficient_scope"`, so the client can ask for a wider grant.

`oauth_resource` and the authorization server URLs must use `https`, except
on loopback hosts during development.

### Token verifiers

A verifier is any callable that takes the raw token and returns its claims as
a mapping, or `None` to reject it. `IntrospectionTokenVerifier` calls an
[RFC 7662](https://www.rfc-editor.org/rfc/rfc7662) introspection endpoint with
HTTP Basic client authentication. It uses only the standard library:

- it refuses redirects and reads at most 64 KiB of response;
- it requires `https` except on loopback hosts;
- it caches active results for up to 60 seconds, never past the token's `exp`,
  keyed by a SHA-256 hash of the token, and holds at most 1,024 entries;
- it does not cache inactive results;
- it fails closed on network and protocol errors, and never logs tokens.

To validate JWTs locally instead, pass a function that checks the signature
with a JWT library and returns the claims. On `AsyncMCPServer`, a coroutine
function is awaited and a plain function runs in a worker thread. A class
whose `__call__` is `async` is not detected as a coroutine function; wrap it
in an `async def` to avoid the thread hop.

### API keys alongside OAuth

List `OAuthResourceMixin` before `APIKeyAuthMixin`; the reverse order raises
`TypeError`. A bearer token that fails OAuth validation is then tried as an
API key, so LAN clients keep using keys while remote clients use OAuth.
Scope rules apply only to OAuth principals. API-key principals keep their
roles and tool allow-lists.

Raw TCP stays refused. stdio is not authenticated.
