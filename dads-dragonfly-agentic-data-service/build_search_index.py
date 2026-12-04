#!/usr/bin/env python3
# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Introspect the review:* JSON documents actually stored in Dragonfly and
(re)build a search index over them, deriving field types from the paths and
values present in the live data (including fields added after the initial
load, like the $.embedding vector from add_embeddings.py)."""

import argparse
import re
import sys

import redis
from redis.commands.search.field import NumericField, TagField, TextField, VectorField
from redis.commands.search.index_definition import IndexDefinition, IndexType

from dragonfly_client import DEFAULT_URI, connect

INDEX_NAME = "idx_musicequipment_reviews"
KEY_PREFIX = "review:"
MAX_ARRAY_INDEX = 20
MAX_STRING_SAMPLES = 500
VECTOR_MIN_DIM = 8  # arrays at least this long (all-numeric) are treated as vectors, not tuples


def walk(value, path, stats, vector_stats, warnings):
    if isinstance(value, dict):
        for key, child in value.items():
            walk(child, f"{path}.{key}", stats, vector_stats, warnings)
    elif isinstance(value, list):
        is_flat_numeric = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value)
        if is_flat_numeric and len(value) >= VECTOR_MIN_DIM:
            vector_stats.setdefault(path, set()).add(len(value))
            return
        if len(value) > MAX_ARRAY_INDEX:
            warnings.add(
                f"{path}[*]: array of length {len(value)} exceeds "
                f"MAX_ARRAY_INDEX={MAX_ARRAY_INDEX}, extra elements dropped from schema"
            )
        for i, child in enumerate(value[:MAX_ARRAY_INDEX]):
            walk(child, f"{path}[{i}]", stats, vector_stats, warnings)
    elif value is None:
        return
    else:
        entry = stats.setdefault(path, {"types": set(), "samples": []})
        entry["types"].add(type(value))
        if isinstance(value, str) and len(entry["samples"]) < MAX_STRING_SAMPLES:
            entry["samples"].append(value)


def scan_keys(r):
    cursor = 0
    while True:
        cursor, keys = r.scan(cursor=cursor, match=f"{KEY_PREFIX}*", count=1000)
        yield from keys
        if cursor == 0:
            break


def discover_schema(r):
    stats = {}
    vector_stats = {}
    warnings = set()

    keys = list(scan_keys(r))
    for i in range(0, len(keys), 500):
        batch = keys[i : i + 500]
        pipe = r.pipeline(transaction=False)
        for key in batch:
            pipe.json().get(key)
        for record in pipe.execute():
            if record is not None:
                walk(record, "$", stats, vector_stats, warnings)

    return stats, vector_stats, warnings


def choose_field_type(path, entry, warnings):
    types = entry["types"]
    if bool in types:
        return "TAG"
    if types <= {int, float}:
        return "NUMERIC"
    if types == {str}:
        if any(re.search(r"\s", s) for s in entry["samples"]):
            return "TEXT"
        return "TAG"
    warnings.add(f"{path}: mixed/unhandled types {sorted(t.__name__ for t in types)}, defaulting to TEXT")
    return "TEXT"


def alias_for(path):
    alias = re.sub(r"^\$\.?", "", path)
    alias = re.sub(r"[^0-9a-zA-Z]+", "_", alias).strip("_")
    return alias or "root"


def build_fields(stats, vector_stats, warnings):
    fields = []
    schema_summary = []
    for path in sorted(stats):
        field_type = choose_field_type(path, stats[path], warnings)
        alias = alias_for(path)
        if field_type == "TAG":
            fields.append(TagField(path, as_name=alias))
        elif field_type == "TEXT":
            fields.append(TextField(path, as_name=alias))
        else:
            fields.append(NumericField(path, as_name=alias, sortable=True))
        schema_summary.append((path, alias, field_type))

    for path in sorted(vector_stats):
        dims = vector_stats[path]
        alias = alias_for(path)
        if len(dims) != 1:
            warnings.add(f"{path}: inconsistent vector dimensions {sorted(dims)} across records, skipping")
            continue
        dim = next(iter(dims))
        fields.append(
            VectorField(
                path,
                "HNSW",
                {"TYPE": "FLOAT32", "DIM": dim, "DISTANCE_METRIC": "COSINE"},
                as_name=alias,
            )
        )
        schema_summary.append((path, alias, f"VECTOR(HNSW, DIM={dim})"))

    return fields, schema_summary


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "-U", "--uri", default=DEFAULT_URI,
        help="DragonflyDB connection URI, e.g. redis://host:6379 or "
             "rediss://user:pass@host:6385 for TLS (default: %(default)s)",
    )
    return parser.parse_args()


def main():
    args = parse_args()

    r = connect(args.uri)

    stats, vector_stats, warnings = discover_schema(r)
    fields, schema_summary = build_fields(stats, vector_stats, warnings)

    print("Discovered schema:")
    for path, alias, field_type in schema_summary:
        print(f"  {path:20s} AS {alias:20s} {field_type}")

    if warnings:
        print("\nWarnings:", file=sys.stderr)
        for w in sorted(warnings):
            print(f"  {w}", file=sys.stderr)

    try:
        r.ft(INDEX_NAME).info()
        print(f"\nDropping existing index '{INDEX_NAME}' (documents are kept)...")
        r.ft(INDEX_NAME).dropindex(delete_documents=False)
    except redis.ResponseError:
        pass  # index didn't exist

    r.ft(INDEX_NAME).create_index(
        fields,
        definition=IndexDefinition(prefix=[KEY_PREFIX], index_type=IndexType.JSON),
    )

    print(f"Created index '{INDEX_NAME}' on prefix '{KEY_PREFIX}'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
