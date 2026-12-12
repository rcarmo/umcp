"""2026-07-28 conformance fixtures: structure checks and the cases umcp must pass today.

umcp does not implement 2026-07-28. The ``current`` cases pin the legacy-era
behaviour that lets dual-era clients fall back to ``initialize``; ``planned``
cases specify a future implementation (see docs/MCP_2026_07_28.md).
"""

from __future__ import annotations

import http.client
import json
import socket
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from umcp_shared import SUPPORTED_PROTOCOL_VERSIONS

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = json.loads((ROOT / "tests/conformance/fixtures/mcp-2026-07-28.json").read_text())
SERVER = ROOT / "tests/conformance/fixture_server.py"
CASES = {case["id"]: case for case in FIXTURES["cases"]}
CURRENT = [case for case in FIXTURES["cases"] if case["phase"] == "current"]


def test_fixture_file_is_well_formed():
    assert FIXTURES["revision"] == "2026-07-28"
    assert len(CASES) == len(FIXTURES["cases"]), "duplicate case ids"
    for case in FIXTURES["cases"]:
        assert case["phase"] in FIXTURES["phases"], case["id"]
        assert case["transport"] in ("stdio", "http", "any"), case["id"]
        assert set(case["expect"]) <= set(FIXTURES["expect_keys"]), case["id"]
        assert case.get("depends_on") in (None, *CASES), case["id"]
        assert case["request"]["jsonrpc"] == "2.0" and "id" in case["request"], case["id"]
        if case["transport"] != "stdio":
            assert "headers" in case, f"{case['id']} needs HTTP headers"
    assert CURRENT, "no current cases"


def test_2026_07_28_is_not_advertised():
    assert "2026-07-28" not in SUPPORTED_PROTOCOL_VERSIONS


def check(expect: dict, response: dict | None, status: int | None = None) -> None:
    if "http_status" in expect:
        assert status == expect["http_status"]
    error = response.get("error") if isinstance(response, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if "error_code" in expect:
        assert code == expect["error_code"], response
    if "error_code_not_in" in expect:
        assert code not in expect["error_code_not_in"], response
    if "result_subset" in expect:
        result = response["result"]
        for key, value in expect["result_subset"].items():
            assert result.get(key) == value, (key, result)


@pytest.fixture(params=["sync", "async"])
def mode(request):
    return request.param


@pytest.mark.parametrize("case", [c for c in CURRENT if c["transport"] in ("stdio", "any")], ids=lambda c: c["id"])
def test_current_stdio_cases(case, mode, tmp_path):
    process = subprocess.run(
        [sys.executable, str(SERVER), mode],
        input=json.dumps(case["request"]) + "\n", capture_output=True, text=True, cwd=tmp_path, timeout=30,
    )
    responses = [json.loads(line) for line in process.stdout.splitlines() if line.strip()]
    assert len(responses) == 1, process.stdout
    check(case["expect"], responses[0])


@pytest.mark.parametrize("case", [c for c in CURRENT if c["transport"] in ("http", "any")], ids=lambda c: c["id"])
def test_current_http_cases(case, mode, tmp_path):
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen([sys.executable, str(SERVER), mode, "--http", "--port", str(port)],
                               cwd=tmp_path, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                with closing(socket.create_connection(("127.0.0.1", port), timeout=0.2)):
                    break
            except OSError:
                assert process.poll() is None and time.monotonic() < deadline, "server did not start"
                time.sleep(0.05)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **case.get("headers", {})}
        connection.request("POST", "/mcp", body=json.dumps(case["request"]), headers=headers)
        response = connection.getresponse()
        body = response.read()
        connection.close()
        check(case["expect"], json.loads(body) if body else None, response.status)
    finally:
        process.terminate()
        process.wait(timeout=5)
