"""Interoperability with the official MCP Python and TypeScript SDK clients.

These tests are opt-in because the SDKs are not runtime dependencies. Run
``make conformance`` to install pinned SDKs under the project temp root and
run this module, or point the environment variables at existing installs:

* ``UMCP_CONFORMANCE_PYTHON``: a Python interpreter with the ``mcp`` package.
* ``UMCP_CONFORMANCE_NODE_PATH``: a ``node_modules`` directory containing
  ``@modelcontextprotocol/sdk``.

Each case negotiates one protocol revision against the sync or async fixture
server over stdio or Streamable HTTP. It checks version-gated tool results and
errors, notification delivery, and (over HTTP) GET stream resumption.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from umcp_shared import SUPPORTED_PROTOCOL_VERSIONS

HERE = Path(__file__).parent / "conformance"
REVISIONS = list(SUPPORTED_PROTOCOL_VERSIONS)
SDK_PYTHON = os.environ.get("UMCP_CONFORMANCE_PYTHON", "")
SDK_NODE_PATH = os.environ.get("UMCP_CONFORMANCE_NODE_PATH", "")
NODE = shutil.which("node")

needs_python_sdk = pytest.mark.skipif(not SDK_PYTHON, reason="UMCP_CONFORMANCE_PYTHON not set")
needs_ts_sdk = pytest.mark.skipif(not (SDK_NODE_PATH and NODE), reason="UMCP_CONFORMANCE_NODE_PATH or node not available")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module", params=["sync", "async"])
def http_server(request):
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, str(HERE / "fixture_server.py"), request.param, "--http", "--port", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.05)
    else:
        proc.kill()
        pytest.fail("fixture server did not start")
    yield f"http://127.0.0.1:{port}/mcp"
    proc.terminate()
    proc.wait(timeout=10)


def _run(command: list[str], env: dict[str, str] | None = None) -> dict:
    proc = subprocess.run(command, capture_output=True, text=True, timeout=120, env={**os.environ, **(env or {})})
    lines = proc.stdout.strip().splitlines()
    assert lines, f"client produced no output:\n{proc.stderr[-2000:]}"
    observed = json.loads(lines[-1])
    assert proc.returncode == 0 and not observed["failures"], observed
    return observed


@needs_python_sdk
@pytest.mark.parametrize("server", ["sync", "async"])
@pytest.mark.parametrize("revision", REVISIONS)
def test_python_sdk_stdio(revision, server):
    observed = _run([SDK_PYTHON, str(HERE / "python_client.py"), "stdio", revision, "legacy", sys.executable, server])
    assert observed["protocolVersion"] == revision


@needs_python_sdk
@pytest.mark.parametrize("revision", REVISIONS)
def test_python_sdk_streamable_http(revision, http_server):
    observed = _run([SDK_PYTHON, str(HERE / "python_client.py"), "http", revision, "legacy", http_server])
    assert observed["protocolVersion"] == revision
    assert observed["resumed"] is True


@needs_python_sdk
def test_python_sdk_discover_probe_falls_back_to_initialize(http_server):
    # The SDK probes 2026-07-28 server/discover first; umcp does not advertise
    # that revision, so the client must fall back to the initialize handshake.
    observed = _run([SDK_PYTHON, str(HERE / "python_client.py"), "http", REVISIONS[0], "auto", http_server])
    assert observed["protocolVersion"] == REVISIONS[0]


@needs_ts_sdk
@pytest.mark.parametrize("server", ["sync", "async"])
@pytest.mark.parametrize("revision", REVISIONS)
def test_typescript_sdk_stdio(revision, server):
    _run([NODE, str(HERE / "ts_client.mjs"), "stdio", revision, sys.executable, server], env={"NODE_PATH": SDK_NODE_PATH})


@needs_ts_sdk
@pytest.mark.parametrize("revision", REVISIONS)
def test_typescript_sdk_streamable_http(revision, http_server):
    observed = _run([NODE, str(HERE / "ts_client.mjs"), "http", revision, http_server], env={"NODE_PATH": SDK_NODE_PATH})
    assert observed["protocolVersion"] == revision
    assert observed["resumed"] is True
