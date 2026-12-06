#!/usr/bin/env python3
# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""
Seeds the grounding knowledge base from the Markdown files shipped under
knowledge/builtin/, writing them into the same DragonflyRedisStore agent.py
reads at runtime.

Usage:
    python seed_knowledge.py [-U redis://host:7900]

Run it after editing anything under knowledge/builtin/. Each chunk is keyed by
its source path (<relative/path.md>#chunkN), so a re-run overwrites the
previous pass in place rather than accumulating near-duplicate entries --
seeding twice leaves the store exactly as seeding once did.
"""

import argparse
import asyncio
import sys
import time
from pathlib import Path

from redisvl.utils.vectorize import HFTextVectorizer

from agent import DragonflyRedisStore, HFVectorizerEmbeddings, _system_knowledge_ns
from settings import (
    EMBEDDING_DIMS,
    EMBEDDING_MODEL,
    KNOWLEDGE_CHUNK_OVERLAP_WORDS,
    KNOWLEDGE_CHUNK_WORDS,
    KNOWLEDGE_MANIFEST,
    STORE_PREFIX,
    STORE_VECTOR_PREFIX,
    build_redis_url,
    parse_dragonfly_uri,
)


def _parse_entry(rel_path: str, raw: str) -> dict:
    # A frontmatter library would be a dependency bought for three files
    # carrying two keys between them. The format below is small enough that
    # hand-parsing it costs less than the install, and the errors below name
    # the offending file, which is as much as a YAML parser would give here.
    lines = raw.splitlines()
    if not lines or not lines[0].startswith("# "):
        raise ValueError(f"{rel_path}: first line must be '# <title>'")
    title = lines[0][2:].strip()

    meta = {"kind": "", "domain": ""}
    i = 1
    while i < len(lines):
        key, sep, value = lines[i].partition(":")
        if not sep or key.strip() not in meta:
            break
        meta[key.strip()] = value.strip()
        i += 1

    if meta["kind"] not in ("rule", "fact"):
        raise ValueError(f"{rel_path}: kind must be 'rule' or 'fact' (got {meta['kind']!r})")

    body = "\n".join(lines[i:]).lstrip("\n").strip()
    return {"title": title, "kind": meta["kind"], "domain": meta["domain"], "body": body}


def _chunk(body: str) -> list[str]:
    words = body.split()
    if len(words) <= KNOWLEDGE_CHUNK_WORDS:
        return [body]
    step = KNOWLEDGE_CHUNK_WORDS - KNOWLEDGE_CHUNK_OVERLAP_WORDS
    chunks = []
    for start in range(0, len(words), step):
        chunks.append(" ".join(words[start:start + KNOWLEDGE_CHUNK_WORDS]))
        if start + KNOWLEDGE_CHUNK_WORDS >= len(words):
            break
    return chunks


def _load(builtin: Path) -> list[tuple[str, dict]]:
    found = {path.relative_to(builtin).as_posix() for path in builtin.rglob("*.md")}
    missing = KNOWLEDGE_MANIFEST - found
    unexpected = found - KNOWLEDGE_MANIFEST
    if missing or unexpected:
        # This repo has no pytest suite, so nothing else ever compares the
        # manifest against the tree. Refusing here is the only enforcement
        # there is, and it has to happen before the first write: a stray file
        # seeded once stays in the store as shipped content long after it is
        # deleted from disk.
        print(f"seed_knowledge: {builtin} disagrees with settings.KNOWLEDGE_MANIFEST")
        if missing:
            print("  in the manifest but not on disk: " + ", ".join(sorted(missing)))
        if unexpected:
            print("  on disk but not in the manifest: " + ", ".join(sorted(unexpected)))
        sys.exit(1)

    try:
        return [
            (rel_path, _parse_entry(rel_path, (builtin / rel_path).read_text(encoding="utf-8")))
            for rel_path in sorted(found)
        ]
    except ValueError as exc:
        print(f"seed_knowledge: {exc}")
        sys.exit(1)


async def _seed(uri: str, entries: list[tuple[str, dict]]) -> None:
    host, port, _username, _password, use_tls = parse_dragonfly_uri(uri)
    print(f"Dragonfly: {host}:{port} ({'TLS' if use_tls else 'plaintext'})")

    vectorizer = HFTextVectorizer(model=EMBEDDING_MODEL)
    index_cfg = {"embed": HFVectorizerEmbeddings(vectorizer), "dims": EMBEDDING_DIMS, "fields": ["text"]}

    async with DragonflyRedisStore.from_conn_string(
        uri,
        index=index_cfg,
        store_prefix=STORE_PREFIX,
        vector_prefix=STORE_VECTOR_PREFIX,
    ) as store:
        await store.setup()

        total = 0
        written: set[str] = set()
        for rel_path, entry in entries:
            chunks = _chunk(entry["body"])
            for i, text in enumerate(chunks):
                title = entry["title"] if i == 0 else f"{entry['title']} (part {i + 1})"
                # No index=False here, unlike set_dataset_description's write to
                # DATASET_DESCRIPTIONS_NS. These entries have to be embedded or
                # _search_domain_facts never finds them, and that failure is
                # silent -- fact lookup just returns nothing, with no error.
                await store.aput(
                    _system_knowledge_ns("builtin"),
                    f"{rel_path}#chunk{i}",
                    {
                        "text": text,
                        "title": title,
                        "domain": entry["domain"],
                        "kind": entry["kind"],
                        "source": rel_path,
                        "ts": time.time(),
                    },
                )
            total += len(chunks)
            print(f"  {rel_path}: {len(chunks)} chunk(s)")
            written.update(f"{rel_path}#chunk{i}" for i in range(len(chunks)))

        # Overwriting in place only covers keys this pass writes. A file
        # removed, renamed, or shortened to fewer chunks leaves its old keys
        # behind, still searchable as shipped content, so drop them here.
        ns = _system_knowledge_ns("builtin")
        stale = [item.key for item in await store.asearch(ns, limit=1000) if item.key not in written]
        for key in stale:
            await store.adelete(ns, key)
            print(f"  removed stale entry {key}")

        print(f"Seeded {len(entries)} file(s), {total} chunk(s).")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Seed the grounding knowledge base from knowledge/builtin/")
    p.add_argument(
        "-U", "--uri", default=build_redis_url(),
        help="DragonflyDB connection URI, e.g. redis://host:6379 or "
             "rediss://user:pass@host:6385 for TLS (default: %(default)s)",
    )
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    entries = _load(Path(__file__).parent / "knowledge" / "builtin")
    asyncio.run(_seed(args.uri, entries))
