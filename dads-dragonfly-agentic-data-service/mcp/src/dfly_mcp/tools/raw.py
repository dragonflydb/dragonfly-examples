# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Escape hatch for anything not covered by the typed data-type tools (JSON, Bloom, FT.CREATE, ...)."""

from ..app import mcp
from ..client import get_client
from ._coerce import coerce_list

_BLOCKED_COMMANDS = {
    "FLUSHALL",
    "FLUSHDB",
    "SHUTDOWN",
    "CONFIG",
    "DEBUG",
    "CLUSTER",
    "ACL",
    "REPLICAOF",
    "SLAVEOF",
    "MODULE",
    "SAVE",
    "BGSAVE",
    "BGREWRITEAOF",
    "MONITOR",
    "CLIENT",
}


@mcp.tool()
def redis_command(command: str, args: list[str] | str | None = None):
    """Run any Redis/Dragonfly command when dedicated tools don't work (e.g. HGETALL <key>, JSON.GET <key>,
    'SCAN 0 MATCH topk* LIMIT 100000' ). Administrative/destructive commands (FLUSHALL, CONFIG, SHUTDOWN, CLUSTER, ACL, ...)
    are blocked.
    """
    if command.upper() in _BLOCKED_COMMANDS:
        raise ValueError(f"Command '{command}' is not permitted through this tool.")
    args = coerce_list(args, "args")
    return get_client().execute_command(command, *(args or []))
