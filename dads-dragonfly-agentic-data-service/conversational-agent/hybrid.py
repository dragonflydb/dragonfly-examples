# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""
Wrapper around Dragonfly's FT.HYBRID command (v1.39+), which fuses full-text
and vector scoring in one query -- see
https://github.com/dragonflydb/dragonfly/pull/7420 and, for the Redis-side
command this mirrors, https://redis.io/blog/hybrid-search-explained/.

Two things below were verified against a live Dragonfly 1.39.0 instance
before this module was written, because the PR's own test fixtures don't
state them and getting either wrong silently inverts a ranking:

1. In `COMBINE LINEAR n ALPHA a BETA b`, ALPHA weights the SEARCH (text)
   score and BETA weights the VSIM (vector) score.

2. `VSIM ... RANGE <n>` and `FILTER <expr>` do NOT restrict FT.HYBRID's
   candidate set on this build. A vector at cosine distance 1.0 still came
   back under `RANGE 0.001`; a `FILTER` clause that correctly restricts
   plain `FT.SEARCH` to 2 of 4 matching documents left all 4 in FT.HYBRID's
   results. Only `COMBINE` (the fusion) and `LIMIT` reliably take effect.
   Restriction -- success flags, ownership, a distance/score floor -- has to
   happen client-side, exactly like `DragonflySemanticCache.check()` and
   `_find_similar_tool_use()` already do today for plain KNN. `keep()` below
   is that step, applied uniformly so every caller gets it for free instead
   of re-deriving it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence, Union

from settings import TOOL_CALL_STDOUT_LOG


def escape_hybrid_text(text: str) -> str:
    """Reduce free text to parser-safe tokens for the SEARCH clause. Every
    caller here passes a raw user prompt or a stored fact, never a hand-built
    query string -- the right behavior is "treat this as a bag of words", so
    strip everything that isn't a word character or whitespace rather than
    trying to selectively escape the query parser's special characters.
    A prior narrower version only stripped a hand-picked set (@:{}|()"-~*^)
    and missed '?', which throws "Query syntax error in SEARCH clause" and
    was silently swallowed by hybrid_search()'s blanket except -- caught only
    by testing against a live query containing a '?', not by reasoning about
    the character set up front."""
    stripped = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", stripped).strip()


@dataclass(frozen=True)
class Linear:
    alpha: float  # weight on the SEARCH (text) score
    beta: float   # weight on the VSIM (vector) score


@dataclass(frozen=True)
class RRF:
    constant: Optional[int] = None  # Dragonfly default: 60
    window: Optional[int] = None


Fusion = Union[Linear, RRF]


@dataclass(frozen=True)
class HybridHit:
    key: str                 # "" when the query didn't LOAD a real key-bearing field
    score: float
    fields: dict[str, str]


def _fusion_args(fusion: Fusion) -> list[str]:
    if isinstance(fusion, RRF):
        args = ["COMBINE", "RRF", "0"]
        if fusion.constant is not None:
            args += ["CONSTANT", str(fusion.constant)]
        if fusion.window is not None:
            args += ["WINDOW", str(fusion.window)]
        return args
    return ["COMBINE", "LINEAR", "4", "ALPHA", str(fusion.alpha), "BETA", str(fusion.beta)]


def _decode(v: Any) -> str:
    return v.decode() if isinstance(v, bytes) else v


def _parse_hybrid_reply(raw: Any, score_alias: str) -> list[HybridHit]:
    # Reply shape: [b'total_results', N, b'results', [[field, value, ...], ...], b'warnings', [...], ...]
    try:
        top = {_decode(raw[i]): raw[i + 1] for i in range(0, len(raw), 2)}
        rows = top.get("results", [])
    except Exception:
        return []
    hits: list[HybridHit] = []
    for row in rows:
        data = {_decode(row[i]): _decode(row[i + 1]) for i in range(0, len(row), 2)}
        key = data.pop("__key", "") or data.get("key", "")
        score = float(data.pop(score_alias, data.pop("__score", 0.0)) or 0.0)
        hits.append(HybridHit(key=key, score=score, fields=data))
    return hits


async def hybrid_search(
    redis_client,
    index: str,
    *,
    text: str,
    vector_field: str,
    vector: bytes,
    fusion: Fusion,
    load_fields: Sequence[str] = (),
    limit: int = 10,
    score_alias: str = "hybrid_score",
) -> list[HybridHit]:
    """Issue one FT.HYBRID query and parse the reply into HybridHit -- no raw
    Redis reply shape crosses this function's return. `limit` is the
    candidate-pool size fetched from Dragonfly, not the final count a caller
    shows -- see `keep()` for narrowing an unfiltered pool down.

    Returns [] on any error (missing index, search module unavailable, a
    malformed reply) -- hybrid retrieval is always an enhancement to a
    prompt or a hint list, never something a turn should fail over.
    """
    escaped = escape_hybrid_text(text)
    cmd: list[Any] = [
        "FT.HYBRID", index,
        "SEARCH", escaped or "*",
        "VSIM", f"@{vector_field}", "$vec",
        *_fusion_args(fusion),
        "YIELD_SCORE_AS", score_alias,
    ]
    if load_fields:
        cmd += ["LOAD", str(len(load_fields))] + [f"@{f}" for f in load_fields]
    cmd += ["LIMIT", "0", str(limit), "PARAMS", "2", "vec", vector]

    try:
        raw = await redis_client.execute_command(*cmd)
    except Exception as e:
        if TOOL_CALL_STDOUT_LOG:
            print(
                f"\n\n[hybrid_search] FT.HYBRID {index} failed: {e} "
                f"(SEARCH {escaped or '*'!r})\n",
                flush=True,
            )
        return []
    return _parse_hybrid_reply(raw, score_alias)


def keep(
    hits: Sequence[HybridHit],
    *,
    where: Optional[Callable[[HybridHit], bool]] = None,
    min_score: Optional[float] = None,
    limit: Optional[int] = None,
) -> list[HybridHit]:
    """Apply the client-side restriction FT.HYBRID's FILTER/RANGE don't
    provide on this build (see module docstring). `where` checks fields
    (success/ownership/etc.); `min_score` is a floor on the fused score
    -- meaningful for LINEAR's normalized blend, not for RRF's rank-only
    score, so pass None for an RRF query. `limit` re-caps the pool after
    filtering, since the pool fetched from `hybrid_search` is sized larger
    than the final count a caller shows."""
    result = list(hits)
    if where is not None:
        result = [h for h in result if where(h)]
    if min_score is not None:
        result = [h for h in result if h.score >= min_score]
    if limit is not None:
        result = result[:limit]
    return result
