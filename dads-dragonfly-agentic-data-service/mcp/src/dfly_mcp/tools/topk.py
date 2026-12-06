# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""CRUD tools for Dragonfly's Top-K structure (RedisBloom-compatible TOPK.* commands).

A Top-K structure tracks the k heaviest-hitting items seen so far, using bounded
memory (probabilistic — counts and membership are approximate).
"""

from ..app import mcp
from ..client import get_client
from ._coerce import coerce_list


@mcp.tool()
def topk_reserve(key: str, k: int, width: int = 8, depth: int = 7, decay: float = 0.9) -> bool:
    """Create a new Top-K structure targeting the top k items."""
    return bool(get_client().topk().reserve(key, k, width, depth, decay))


@mcp.tool()
def topk_add(key: str, items: list[str] | str) -> list[str | None]:
    """Add one or more items, returning the item dropped out of the list for each (or None)."""
    items = coerce_list(items, "items")
    return get_client().topk().add(key, *items)


@mcp.tool()
def topk_incrby(key: str, items: list[str] | str, increments: list[int] | str) -> list[str | None]:
    """Increment the count of specific items by a set integer (parallel items/increments lists)."""
    items = coerce_list(items, "items")
    increments = [int(x) for x in coerce_list(increments, "increments")]
    return get_client().topk().incrby(key, items, increments)


@mcp.tool()
def topk_query(key: str, items: list[str] | str) -> list[bool]:
    """Check whether specified items are currently in the Top-K list."""
    items = coerce_list(items, "items")
    return [bool(x) for x in get_client().topk().query(key, *items)]


@mcp.tool()
def topk_count(key: str, items: list[str] | str) -> list[int]:
    """Return the estimated counts for specified items."""
    items = coerce_list(items, "items")
    return get_client().topk().count(key, *items)


@mcp.tool()
def topk_list(key: str, with_count: bool = False) -> list[str] | dict[str, int]:
    """Return all items currently tracked in the Top-K list, optionally with their counts."""
    result = get_client().topk().list(key, withcount=with_count)
    if not with_count:
        return result
    return dict(zip(result[0::2], result[1::2]))


@mcp.tool()
def topk_info(key: str) -> dict[str, int]:
    """Return configuration info (k, width, depth, decay) for a Top-K structure."""
    return vars(get_client().topk().info(key))
