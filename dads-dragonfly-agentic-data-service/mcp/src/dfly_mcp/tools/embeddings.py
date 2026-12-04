# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Generate and store embedding vectors for existing keys, so they become searchable
with vector_search (or a hand-written FT.SEARCH KNN query).

This is the write-side counterpart to vector.py's vector_search: it doesn't query
anything, it populates the VECTOR field a later vector_search/FT.SEARCH needs. Point it
at any set of keys sharing a prefix, tell it which attribute holds the source text and
whether the keys are HASHes or JSON documents, and it embeds that text with the same
model vector_search uses.

Every embedded key also gets a numeric embedding_last_updated (unix seconds) attribute
written alongside the vector, purely for lifecycle management — source data can change
after a key was embedded, and there's no other record of when the embedding was last
computed. Pass staleness_seconds to make this tool self-skipping: a key is (re)embedded
only if it has no embedding_last_updated yet, or that timestamp is older than
staleness_seconds; otherwise it's left untouched. Leave staleness_seconds unset to always
(re)embed every matching key regardless of embedding_last_updated.
"""

import time
from typing import Literal

from ..app import mcp
from ..client import get_client
from .vector import _get_vectorizer


def _json_path(attribute: str) -> str:
    """Normalize a bare attribute name into a JSONPath ("reviewText" -> "$.reviewText").
    Left untouched if the caller already passed a JSONPath (leading "$")."""
    return attribute if attribute.startswith("$") else f"$.{attribute}"


def _scan_keys(client, prefix: str, count: int = 1000):
    cursor = 0
    while True:
        cursor, keys = client.scan(cursor=cursor, match=f"{prefix}*", count=count)
        yield from keys
        if cursor == 0:
            break


def _batched(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]


@mcp.tool()
def create_embeddings(
    key_prefix: str,
    key_type: Literal["hash", "json"],
    source_attribute: str,
    embedding_attribute: str = "embedding",
    timestamp_attribute: str = "embedding_last_updated",
    staleness_seconds: float | None = None,
    batch_size: int = 256,
    limit: int | None = None,
) -> dict:
    """Embed source_attribute for every key under key_prefix; write the vector to
    embedding_attribute plus a numeric embedding_last_updated (unix seconds) timestamp.
    Uses the same model vector_search does.

    key_type="hash": attributes are plain hash fields; embedding stored as packed
    float32 (don't read it back via hash_get/redis_command — decode error; ft_search/
    vector_search are unaffected). key_type="json": attributes are JSONPaths
    ("reviewText" -> "$.reviewText"); embedding stored as a JSON float array.

    Keys with missing/empty source_attribute are skipped. Pass staleness_seconds to
    skip keys whose embedding_last_updated is still within that many seconds (unset =
    always re-embed). `limit` caps how many keys are processed.
    """
    if key_type not in ("hash", "json"):
        raise ValueError('key_type must be "hash" or "json"')

    client = get_client()
    vectorizer = _get_vectorizer()

    keys = list(_scan_keys(client, key_prefix))
    if limit is not None:
        keys = keys[:limit]

    embedded = 0
    skipped_empty = []
    skipped_fresh = []

    for key_batch in _batched(keys, batch_size):
        if key_type == "json":
            raw_texts = client.json().mget(key_batch, _json_path(source_attribute))
            texts = [t[0] if t else None for t in raw_texts]
            if staleness_seconds is not None:
                raw_ts = client.json().mget(key_batch, _json_path(timestamp_attribute))
                timestamps = [t[0] if t else None for t in raw_ts]
            else:
                timestamps = [None] * len(key_batch)
        else:
            if staleness_seconds is not None:
                pipe = client.pipeline(transaction=False)
                for k in key_batch:
                    pipe.hmget(k, [source_attribute, timestamp_attribute])
                rows = pipe.execute()
                texts = [row[0] for row in rows]
                timestamps = [row[1] for row in rows]
            else:
                texts = [client.hget(k, source_attribute) for k in key_batch]
                timestamps = [None] * len(key_batch)

        now = int(time.time())
        to_embed_keys = []
        to_embed_texts = []
        for key, text, ts in zip(key_batch, texts, timestamps):
            if not text:
                skipped_empty.append(key)
                continue
            if staleness_seconds is not None and ts is not None:
                try:
                    age = now - float(ts)
                except (TypeError, ValueError):
                    age = None
                if age is not None and age <= staleness_seconds:
                    skipped_fresh.append(key)
                    continue
            to_embed_keys.append(key)
            to_embed_texts.append(text)

        if not to_embed_texts:
            continue

        as_buffer = key_type == "hash"
        vectors = vectorizer.embed_many(to_embed_texts, batch_size=batch_size, as_buffer=as_buffer)

        pipe = client.pipeline(transaction=False)
        for key, vector in zip(to_embed_keys, vectors):
            if key_type == "json":
                pipe.json().set(key, _json_path(embedding_attribute), vector)
                pipe.json().set(key, _json_path(timestamp_attribute), now)
            else:
                pipe.hset(key, mapping={embedding_attribute: vector, timestamp_attribute: now})
        pipe.execute()
        embedded += len(to_embed_keys)

    return {
        "matched": len(keys),
        "embedded": embedded,
        "skipped_empty": len(skipped_empty),
        "skipped_fresh": len(skipped_fresh),
        "skipped_keys_sample": skipped_empty[:10],
    }
