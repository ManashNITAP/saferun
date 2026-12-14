"""Run the SafeRun MCP server over stdio: ``python -m mcp_server``.

Needs SAFERUN_API_KEY (and SAFERUN_API_URL if the API is not on
http://127.0.0.1:8000). stdout carries the MCP protocol, so nothing else may print
there.
"""

from __future__ import annotations

import os
import sys

from mcp_server.server import build_server


def main() -> None:
    if not os.environ.get("SAFERUN_API_KEY"):
        print(
            "SAFERUN_API_KEY is not set (create one with saferun-cli create-key)", file=sys.stderr
        )
        raise SystemExit(2)
    build_server().run("stdio")


if __name__ == "__main__":
    main()
