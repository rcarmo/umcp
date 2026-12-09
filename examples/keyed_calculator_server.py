#!/usr/bin/env python3
"""Calculator server protected by API keys.

    python examples/keyed_calculator_server.py --http --port 8000 --auth-keys examples/auth_keys.yaml

Clients must send ``Authorization: Bearer <key>``. See docs/AUTH.md.
"""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from calculator_server import CalculatorMCPServer  # noqa: E402

from umcp_auth import APIKeyAuthMixin  # noqa: E402


class KeyedCalculatorServer(APIKeyAuthMixin, CalculatorMCPServer):
    """Calculator tools, reachable only with a configured API key."""


if __name__ == "__main__":
    KeyedCalculatorServer().run()
