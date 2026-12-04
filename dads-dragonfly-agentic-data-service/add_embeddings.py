#!/usr/bin/env python3
# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Add a $.embedding vector field (sentence-transformers/all-mpnet-base-v2,
768 dims) to every review:* JSON document in Dragonfly, computed from
$.reviewText, in a plain float array format usable by FT.SEARCH VECTOR fields."""

import argparse
import sys

from sentence_transformers import SentenceTransformer

from dragonfly_client import DEFAULT_URI, connect

KEY_PREFIX = "review:"
MODEL_NAME = "sentence-transformers/all-mpnet-base-v2"
BATCH_SIZE = 256


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "-U", "--uri", default=DEFAULT_URI,
        help="DragonflyDB connection URI, e.g. redis://host:6379 or "
             "rediss://user:pass@host:6385 for TLS (default: %(default)s)",
    )
    return parser.parse_args()


def scan_keys(r):
    cursor = 0
    while True:
        cursor, keys = r.scan(cursor=cursor, match=f"{KEY_PREFIX}*", count=1000)
        yield from keys
        if cursor == 0:
            break


def batched(iterable, size):
    batch = []
    for item in iterable:
        batch.append(item)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch


def main():
    args = parse_args()

    r = connect(args.uri)
    model = SentenceTransformer(MODEL_NAME)

    keys = list(scan_keys(r))
    total = len(keys)
    print(f"Found {total} keys under prefix '{KEY_PREFIX}'")

    done = 0
    for key_batch in batched(keys, BATCH_SIZE):
        texts = r.json().mget(key_batch, "$.reviewText")
        texts = [t[0] if t else "" for t in texts]

        embeddings = model.encode(texts, batch_size=BATCH_SIZE, show_progress_bar=False)

        pipe = r.pipeline(transaction=False)
        for key, embedding in zip(key_batch, embeddings):
            pipe.json().set(key, "$.embedding", embedding.tolist())
        pipe.execute()

        done += len(key_batch)
        print(f"  {done}/{total} embedded", end="\r")

    print(f"\nDone. Added embeddings to {done} records.")


if __name__ == "__main__":
    sys.exit(main())
