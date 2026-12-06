# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Run ad-hoc Lua against Dragonfly for read-only queries the typed tools don't cover
(e.g. combining several read calls, or reshaping results server-side) — without opening
up arbitrary EVAL, which could just as easily DEL or FLUSHALL.

Safety model: default-deny. The script is statically scanned before it's ever sent to
Dragonfly. Every redis.call/redis.pcall invocation must name its command as a literal
quoted string (not built from a variable/concatenation — that can't be verified), and
that command must be one of the read-only commands in _ALLOWED_COMMANDS (FT.SEARCH,
FT.AGGREGATE, FT._LIST, FT.INFO, SCAN and friends, plain GET/HGET-style reads, ...).
A handful of Lua metaprogramming primitives that could be used to dodge this check
(load/loadstring/dofile/require, debug.*, os.*, io.*, (get|set)metatable, rawget/rawset,
_G, or indexing redis["call"] instead of redis.call) are rejected outright, no matter
what command they might resolve to.

⚠️ Dragonfly gotcha found while building this: this Dragonfly build refuses to run ANY
FT.* command from inside a script ("-ERR This Redis command is not allowed from
script"), even though FT.SEARCH/FT.AGGREGATE/FT._LIST/FT.INFO are in the allow-list
below (kept there since a differently-configured Dragonfly may permit them, and the
validator's job is only to confirm read-only-ness, not guess what the server allows).
In practice this tool is only actually usable today for the non-FT.* reads in
_ALLOWED_COMMANDS (SCAN/HSCAN/..., GET/HGETALL/..., ZRANGE, JSON.GET, ...) — for
FT.SEARCH/FT.AGGREGATE queries, use the dedicated ft_search/ft_aggregate/vector_search
tools directly instead of trying to wrap them in Lua.

Dragonfly quirk (see dragonfly-skills.md): it enforces strict key declaration — a script
touching a key not listed in `keys` fails on its *first* call with a "tried accessing
undeclared key" error, then Dragonfly flags that script body as key-flexible so the next
identical call succeeds. run_readonly_lua retries once, automatically, only for that
specific error — so callers don't need to special-case it themselves.
"""

import re
from typing import Any

import redis

from ..app import mcp
from ..client import get_client
from ._coerce import coerce_list

_ALLOWED_COMMANDS = {
    # RediSearch / search
    "FT.SEARCH", "FT.AGGREGATE", "FT._LIST", "FT.INFO", "FT.TAGVALS",
    "FT.EXPLAIN", "FT.EXPLAINCLI", "FT.PROFILE", "FT.CURSOR",
    # generic key introspection (no KEYS * — use SCAN, per dragonfly-skills.md)
    "SCAN", "TYPE", "EXISTS", "TTL", "PTTL", "DBSIZE", "MEMORY", "OBJECT",
    # strings
    "GET", "MGET", "STRLEN", "GETRANGE",
    # hashes
    "HGET", "HGETALL", "HMGET", "HLEN", "HKEYS", "HVALS", "HEXISTS", "HSTRLEN",
    "HRANDFIELD", "HSCAN",
    # lists
    "LRANGE", "LLEN", "LINDEX", "LPOS",
    # sets
    "SMEMBERS", "SCARD", "SISMEMBER", "SMISMEMBER", "SRANDMEMBER",
    "SINTER", "SUNION", "SDIFF", "SSCAN",
    # sorted sets
    "ZRANGE", "ZRANGEBYSCORE", "ZRANGEBYLEX", "ZREVRANGE", "ZREVRANGEBYSCORE",
    "ZCARD", "ZSCORE", "ZMSCORE", "ZRANK", "ZREVRANK", "ZCOUNT", "ZSCAN",
    # JSON
    "JSON.GET", "JSON.MGET", "JSON.TYPE", "JSON.OBJKEYS", "JSON.OBJLEN",
    "JSON.ARRLEN", "JSON.STRLEN",
    # streams
    "XLEN", "XRANGE", "XREVRANGE", "XREAD",
    # top-k / bloom — read-only members only (TOPK.ADD, BF.ADD etc. are writes, excluded)
    "TOPK.LIST", "TOPK.QUERY", "TOPK.COUNT", "TOPK.INFO",
    "BF.EXISTS", "BF.MEXISTS", "BF.INFO", "BF.CARD",
    # hyperloglog
    "PFCOUNT",
}

# Substrings that make a script unverifiable/dangerous regardless of which redis
# command they might reach — checked lowercase, so also catches comments mentioning
# them (over-conservative on purpose).
_DANGEROUS_TOKENS = (
    "os.", "io.", "load(", "loadstring(", "dofile(", "loadfile(", "require(",
    "debug.", "setmetatable(", "getmetatable(", "rawset(", "rawget(", "rawequal(",
    "collectgarbage(", "redis.breakpoint(", "redis.debug(", "redis[", "redis [",
)

_REDIS_CALL_RE = re.compile(r"redis\.p?call\s*\(", re.IGNORECASE)
_QUOTED_ARG_RE = re.compile(r"""\s*(['"])((?:\\.|(?!\1).)*)\1""")
_GLOBAL_TABLE_RE = re.compile(r"\b_G\b")


def _validate_readonly_lua(script: str) -> None:
    """Raise ValueError if `script` might do anything beyond the read-only commands
    in _ALLOWED_COMMANDS. See module docstring for the exact rules."""
    lowered = script.lower()
    for token in _DANGEROUS_TOKENS:
        if token in lowered:
            raise ValueError(f"Lua script rejected: contains disallowed construct '{token}'.")
    if _GLOBAL_TABLE_RE.search(script):
        raise ValueError("Lua script rejected: direct access to the _G global table is not permitted.")

    for call_match in _REDIS_CALL_RE.finditer(script):
        rest = script[call_match.end():]
        arg_match = _QUOTED_ARG_RE.match(rest)
        if not arg_match:
            raise ValueError(
                "Lua script rejected: every redis.call/redis.pcall must name its command "
                "as a literal quoted string (e.g. redis.call('FT.SEARCH', ...)) — a "
                "dynamically built command can't be verified as read-only."
            )
        # The command argument must be *exactly* that one literal — nothing concatenated
        # onto it (e.g. 'GET' .. 'DEL' resolves to the real, destructive GETDEL command
        # at runtime, even though the leading literal 'GET' alone would pass the allow-list).
        after = rest[arg_match.end():].lstrip()
        if not (after.startswith(",") or after.startswith(")")):
            raise ValueError(
                "Lua script rejected: the command argument to redis.call/redis.pcall must "
                "be a single literal string with nothing concatenated onto it."
            )
        command = arg_match.group(2).upper()
        if command not in _ALLOWED_COMMANDS:
            raise ValueError(
                f"Lua script rejected: '{command}' is not an allowed read-only command. "
                f"Allowed commands: {', '.join(sorted(_ALLOWED_COMMANDS))}."
            )


@mcp.tool()
def run_readonly_lua(script: str, keys: list[str] | str | None = None, args: list[str] | str | None = None) -> Any:
    """Validate `script` as read-only Lua, then EVAL it against Dragonfly. Only used
    when a query genuinely needs to combine multiple reads or reshape results — prefer
    ft_search/ft_aggregate/vector_search directly otherwise.

    Every redis.call/pcall must name its command as a literal quoted string from a
    read-only allow-list (SCAN/HGET/ZRANGE/JSON.GET/etc — see _ALLOWED_COMMANDS);
    writes, admin commands, and Lua metaprogramming tricks are rejected with a
    ValueError before anything reaches Dragonfly.

    `keys` -> Lua KEYS[1..N], `args` -> ARGV[1..N]; every key touched must be declared.
    Retries once automatically on Dragonfly's "tried accessing undeclared key" error.

    Known limitation: this Dragonfly build rejects all FT.* commands from inside a
    script — use ft_search/ft_aggregate/vector_search/list_search_indexes directly
    for those instead.
    """
    _validate_readonly_lua(script)
    client = get_client()
    keys = coerce_list(keys, "keys") or []
    args = coerce_list(args, "args") or []
    try:
        return client.eval(script, len(keys), *keys, *args)
    except redis.exceptions.ResponseError as e:
        if "undeclared key" in str(e).lower():
            return client.eval(script, len(keys), *keys, *args)
        raise
