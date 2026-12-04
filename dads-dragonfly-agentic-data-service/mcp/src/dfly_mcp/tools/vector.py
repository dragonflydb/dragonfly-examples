# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Semantic similarity search — embeds free text and runs a KNN query against a Dragonfly
vector index, instead of the exact-match/full-text matching that ft_search performs.

Reach for this whenever a question is about *meaning* rather than exact keywords: "find
reviews similar to this one", "what's related to X", "closest match to this description".
Prefer it over ft_search for those cases — a keyword search on a paraphrase will miss.

Embeds `text` with the same embedding model the conversational agent and semantic cache
use (redisvl's HFTextVectorizer, backed by sentence-transformers). Set the EMBEDDING_MODEL
env var to the same value used by those components if it's been overridden from the
default (sentence-transformers/all-mpnet-base-v2), otherwise vectors won't be comparable.

Workflow: call list_search_indexes first to find an index with a VECTOR field, then call
vector_search with limit=1 to sanity-check a sample match before running the real query.
"""

from dataclasses import field
import json
from operator import index
import os
import sys
from typing import Any

from redisvl.utils.vectorize import HFTextVectorizer

from ..app import mcp
from ..client import get_client
from .search import MAX_LIMIT, _decode_json_doc_field, _index_fields
from ._coerce import coerce_list

EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "sentence-transformers/all-mpnet-base-v2")

_vectorizer: HFTextVectorizer | None = None


def _get_vectorizer() -> HFTextVectorizer:
    global _vectorizer
    if _vectorizer is None:
        _vectorizer = HFTextVectorizer(model=EMBEDDING_MODEL)
    return _vectorizer


def _find_vector_field(fields: list[dict], index: str) -> str:
    vector_fields = [f["name"] for f in fields if f["type"] == "VECTOR"]
    if not vector_fields:
        raise ValueError(f"Index '{index}' has no VECTOR field.")
    if len(vector_fields) > 1:
        raise ValueError(
            f"Index '{index}' has multiple VECTOR fields {vector_fields}; "
            "pass vector_field explicitly."
        )
    print(f"[_find_vector_field] Using vector field: {vector_fields[0]}", file=sys.stderr)
    return vector_fields[0]


@mcp.tool()
def vector_search(
    index: str,
    text: str,
    vector_field: str | None = None,
    limit: int = 10,
    return_fields: list[str] | str | None = None,
    filter_expression: str | None = None,
) -> dict:
    """Embed `text` and return the `limit` most similar docs in `index` by vector
    distance — for meaning/similarity questions, not exact-keyword ones (use
    ft_search for those). vector_field auto-detects if the index has exactly one
    VECTOR field. filter_expression narrows candidates first (ft_search query
    syntax, default "*"). Sorted by ascending vector_distance (0 = identical).
    """
    return_fields = coerce_list(return_fields, "return_fields")
    limit = min(limit, MAX_LIMIT)
    index_fields = _index_fields(index)
    field = vector_field or _find_vector_field(index_fields, index)
    if return_fields is None:
        return_fields = [f["name"] for f in index_fields if f["name"] != field]
    vector = _get_vectorizer().embed(text, as_buffer=True)

    query = f"({filter_expression or '*'})=>[KNN {limit} @{field} $vec AS vector_distance]"
    fields = [*return_fields, "vector_distance"]
    cmd = [
        "FT.SEARCH", index, query,
        "RETURN", str(len(fields)), *fields,
        "SORTBY", "vector_distance", "ASC",
        "PARAMS", "2", "vec", vector,
        "DIALECT", "2",
    ]

    reply = get_client().execute_command(*cmd)
    total = reply[0] if reply and isinstance(reply[0], int) else 0
    docs = []
    rest = reply[1:]
    i = 0
    while i < len(rest):
        doc_id = rest[i]
        fields = rest[i + 1] if i + 1 < len(rest) else []
        fields = fields if isinstance(fields, dict) else dict(zip(fields[0::2], fields[1::2]))
        docs.append({"id": doc_id, "fields": _decode_json_doc_field(fields)})
        i += 2
    return {"total": total, "results": docs}


@mcp.tool()
def hybrid_search(
    index: str,
    text: str,
    query: str | None = None,
    vector_field: str | None = None,
    limit: int = 10,
    return_fields: list[str] | str | None = None,
    dialect: int = 4,
) -> dict:
    """Combine full-text relevance (FT.HYBRID's QUERY clause) with vector
    similarity (VECTOR_QUERY, a KNN clause) in a single call — for questions
    that mix keyword and semantic intent ("wireless keyboard reviews like this
    one"), where ft_search alone misses paraphrases and vector_search alone
    ignores exact terms.

    `text` is used both as the full-text QUERY and (embedded) as the KNN
    vector, unless `query` overrides the full-text side with a different
    string/expression. vector_field auto-detects if the index has exactly one
    VECTOR field.

    Requires a Dragonfly build with FT.HYBRID support — not yet confirmed
    available on every Dragonfly version (unlike ft_search/ft_aggregate/
    vector_search, which are all long-standing). If the command is unknown to
    the server, this raises a clear "unknown command" error rather than
    silently falling back to plain text or vector search.

    eg: hybrid_search(index="product_idx", text="wireless keyboard")
    """
    return_fields = coerce_list(return_fields, "return_fields")
    limit = min(limit, MAX_LIMIT)
    index_fields = _index_fields(index)
    field = vector_field or _find_vector_field(index_fields, index)

    field = field.strip().lstrip("@")

    if return_fields is None:
        return_fields = [f["name"] for f in index_fields if f["name"] != field]
    vector = _get_vectorizer().embed(text, as_buffer=True)

    # VSIM's clause here is a bare field reference plus the bound param name
    # ("VSIM @field $param"), not a KNN bracket expression -- that bracket
    # syntax belongs to FT.SEARCH's own single-string query argument (see
    # vector_search() above), a different command with a different grammar.
    # Passing the bracket form to FT.HYBRID's VSIM raised "VSIM field must
    # start with @"; verified against a live Dragonfly 1.39.0 instance, and
    # matches the working form conversational-agent/hybrid.py already uses.
    cmd = [
    "FT.HYBRID", index,
    "SEARCH", query if query is not None else text, # Changed from "QUERY"
    "VSIM", f"@{field}", "$query_vec",
    "RETURN", str(len(return_fields)), *return_fields,
    # `limit` was accepted as a parameter but never applied -- every call
    # silently got Dragonfly's own default page size instead. LIMIT 0 <n>
    # matches hybrid.py's own working FT.HYBRID call.
    "LIMIT", "0", str(limit),
    "PARAMS", "2", "query_vec", vector,
    "DIALECT", str(dialect),
    ]

    # Replaces the binary vector with a placeholder so your terminal isn't flooded with binary data
    readable_cmd = [str(x) if x != vector else f"<binary_bytes_len_{len(vector)}>" for x in cmd]
    print(f"\n[DEBUG_CMD] Executing FT.HYBRID array:\n{json.dumps(readable_cmd, indent=2)}\n", file=sys.stderr)

    reply = get_client().execute_command(*cmd)
    # FT.HYBRID's reply is flat, alternating-key-value --
    # ["total_results", N, "results", [[field, value, ...], ...], "warnings", [...], ...] --
    # under this client's actual connection (verified directly against
    # get_client() itself, not just a bare ad-hoc connection: redis-py 7.4.1's
    # default protocol here renders it this way). It is NOT FT.SEARCH's
    # [count, id, fields, id, fields, ...] shape, which the prior parsing below
    # this comment used to assume -- that raised on the first call that
    # actually reached it. A dict is also accepted defensively: a different
    # redis-py version or an explicit protocol=3 connection renders the same
    # reply as a native map instead of a flattened list (observed directly
    # while diagnosing this), and this project already has two different
    # redis-py majors across its venvs (7.4.1 here, 8.1.0 in
    # conversational-agent). Mirrors hybrid.py's _parse_hybrid_reply, which
    # only ever sees the flat-list form because conversational-agent's own
    # client pins protocol=2.
    def _to_str(v: Any) -> Any:
        return v.decode() if isinstance(v, bytes) else v

    if isinstance(reply, dict):
        top = {_to_str(k): v for k, v in reply.items()}
    elif isinstance(reply, (list, tuple)):
        top = {_to_str(reply[i]): reply[i + 1] for i in range(0, len(reply) - 1, 2)}
    else:
        return {"total": 0, "results": []}

    total = top.get("total_results", 0)
    docs = []
    for row in top.get("results", []):
        fields = {_to_str(row[i]): _to_str(row[i + 1]) for i in range(0, len(row) - 1, 2)}
        doc_id = fields.pop("__key", "")
        docs.append({"id": doc_id, "fields": _decode_json_doc_field(fields)})
    return {"total": total, "results": docs}
