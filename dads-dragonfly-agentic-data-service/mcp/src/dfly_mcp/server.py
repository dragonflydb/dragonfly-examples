# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Entrypoint: import tools to register them, then run the MCP server over stdio."""

from .app import mcp
from . import tools  # noqa: F401  (import registers every @mcp.tool())


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
