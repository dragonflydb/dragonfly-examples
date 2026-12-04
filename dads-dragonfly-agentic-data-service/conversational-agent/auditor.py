# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""
Searchable audit record of every call dispatched through choreo (proposal §9).

choreo.py already writes two durable streams per session -- the request a door
submitted and the response a worker produced -- but nothing indexes them, so
until now the only way to ask "which tool-mode API calls errored yesterday, and
how slow were they" was to replay raw stream entries by hand. This module reads
both streams under its own consumer group, `cg_auditor`, and folds each
request/response pair into one JSON document at choreo.audit_doc_key(request_id)
that `sql_query` and `hybrid_search` can both reach.

`cg_auditor` is a separate consumer group, not an extra consumer in `cg_agent`.
A response stream is a fact: every reader wants every entry, and each keeps its
own cursor. Joining `cg_agent` would instead *steal* request entries from the
workers that have to run them. For the same reason it unions every door's
session registry -- choreo.ACTIVE_SESSIONS_KEY and MCP_ACTIVE_SESSIONS_KEY --
rather than reading one: the doors are deliberately kept apart so neither
worker pool can discover the other's sessions, while one index still covers
every call either of them dispatched.

Three properties of the design are load-bearing and easy to undo by accident:

1. One auditor task, never a pool. Each document is read-modify-written whole,
   which is safe only because exactly one consumer ever touches a given
   request_id. The work is small -- two JSON ops and an embedding, not an LLM
   turn -- so a pool buys nothing and would reintroduce the lost-update race
   this avoids. app.py starts exactly one, unlike cg_agent's API_WORKER_COUNT.

2. The merge is order-independent. Request-side and response-side fields are
   disjoint, `outcome: "pending"` is a *default* rather than something the
   request event writes, and the derived fields are recomputed from whatever
   the document holds afterwards. A response delivered before its request, or a
   request redelivered after its response, therefore converges on the same
   document instead of clobbering what the other side already filled in.

3. A vector field is written only once its text exists, and is left off the
   document entirely until then -- never as `[]`. Verified against live
   Dragonfly 1.39.0: a JSON document with an empty array at a VECTOR path is
   dropped from the index *completely*, not merely from that field's KNN, so a
   still-pending call would silently vanish from every query. An absent path
   indexes fine and simply doesn't appear in that field's KNN results, which is
   also the honest answer for a call that has no reply yet.

`ON JSON` with a `VECTOR` field is the first of its kind in this codebase --
idx_tool_log and the semantic cache are both ON HASH -- and the proposal flagged
it as unverified. It works on Dragonfly 1.39.0: FT.CREATE accepts the schema,
JSON.SET with a plain float array indexes, and FT.SEARCH KNN, FT.AGGREGATE and
FT.HYBRID all return correct results against it. FLAT rather than HNSW matches
what the tool-log index already proves on this build.

Every FT.SEARCH here depends on the shared client's RESP2 pin (settings.py
REDIS_PROTOCOL) exactly like the rest of the codebase; run_auditor is handed
app.py's own client, so it inherits that pin rather than restating it.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
from typing import Any, Callable, NoReturn, Optional

from redisvl.index import AsyncSearchIndex
from redisvl.schema import IndexSchema
from redisvl.utils.vectorize import HFTextVectorizer

import choreo
# The canonical sentinel matcher, not a literal "#DFLY-TOOL-ON" substring test:
# it also accepts the #DFLY_TOOL_ON / #DFLYTOOLON spellings a browser user can
# type, so tool_mode here means the same thing it means everywhere else.
from agent import _DFLY_TOOL_TRIGGER_RE, VECTOR_FIELD_ATTRS
from agent import ensure_index as agent_ensure_index
from settings import (
    AUDIT_INDEX_NAME,
    TOOL_CALL_STDOUT_LOG,
    TOOL_LOG_TTL_SECONDS,
)

CG_AUDITOR = "cg_auditor"

PROMPT_VECTOR_PATH = "prompt_vector"
REPLY_VECTOR_PATH = "reply_vector"
PROMPT_VECTOR_FIELD = "prompt_vec"
REPLY_VECTOR_FIELD = "reply_vec"

# Every scalar an audit document carries, with the value a brand-new document
# starts from. `outcome` seeds to "pending" here rather than in the request
# event's own fields, which is what makes a redelivered request harmless: an
# existing document's "ok" overrides this default, so nothing resets it.
# The two vector paths are deliberately absent -- see module docstring point 3.
_DOC_DEFAULTS: dict[str, Any] = {
    "request_id": "",
    "session_id": "",
    "channel": "",
    "actor": "",
    "variant": "",
    "tool_mode": 0,
    "outcome": "pending",
    "prompt": "",
    "reply": "",
    "error": "",
    "sql_wizard_table": "",
    "submitted_at": 0.0,
    "started_at": 0.0,
    "produced_at": 0.0,
    # latency_ms is the whole wait; queue_ms (submitted to a worker picking it
    # up) and run_ms (the turn itself) split it.
    "latency_ms": 0,
    "queue_ms": 0,
    "run_ms": 0,
    # How the chat node answered: agent._run_tool_chat's docstring lists the
    # tool-mode paths, and the chat nodes add the rest (cache_hit, chat_llm, ...).
    "path": "",
    # Per-turn detail derived from the response's activity list and tool refs,
    # so the librarian report can aggregate it without re-reading the streams.
    "cache": "",
    "cache_distance": 0.0,
    "tool_calls": 0,
    "tool_failures": 0,
    "tools": "",
    "tokens": 0,
}

_SORTABLE = {"sortable": True}

# idx_audit. Built once here; ensure_index keeps the live index matching it.
AUDIT_SCHEMA = IndexSchema.from_dict({
    "index": {"name": AUDIT_INDEX_NAME, "prefix": choreo.AUDIT_KEY_PREFIX, "storage_type": "json"},
    "fields": [
        *({"name": n, "type": "tag", "path": f"$.{n}"} for n in (
            "request_id", "session_id", "channel", "actor", "variant", "outcome", "sql_wizard_table",
            "cache", "tools", "path")),
        *({"name": n, "type": "text", "path": f"$.{n}"} for n in ("prompt", "reply", "error")),
        *({"name": n, "type": "numeric", "path": f"$.{n}"} for n in (
            "tool_mode", "cache_distance", "tool_calls", "tool_failures", "tokens", "started_at")),
        *({"name": n, "type": "numeric", "path": f"$.{n}", "attrs": _SORTABLE} for n in (
            "submitted_at", "produced_at", "latency_ms", "queue_ms", "run_ms")),
        {"name": PROMPT_VECTOR_FIELD, "type": "vector", "path": f"$.{PROMPT_VECTOR_PATH}", "attrs": VECTOR_FIELD_ATTRS},
        {"name": REPLY_VECTOR_FIELD, "type": "vector", "path": f"$.{REPLY_VECTOR_PATH}", "attrs": VECTOR_FIELD_ATTRS},
    ],
})

_index_ready = False


def _decode(v: Any) -> str:
    return v.decode() if isinstance(v, bytes) else v


def _log(msg: str) -> None:
    if TOOL_CALL_STDOUT_LOG:
        print(f"\n\n[auditor] {msg}\n", flush=True)


def _as_float(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _sql_wizard_table(raw: str) -> str:
    """The table name out of submit_request's `sql_wizard` field, which is a
    JSON string or "". Only the table is kept: the column list is a per-call
    detail, while the table is what a librarian actually filters on."""
    if not raw:
        return ""
    try:
        return str(json.loads(raw).get("table") or "")
    except Exception:
        return ""


def _request_fields(entry: dict) -> dict:
    prompt = entry.get("prompt", "")
    # An explicit field is the door's own answer; the regex is inference, for
    # the door whose only signal is a sentinel inside the prompt text.
    explicit = entry.get("tool_mode")
    if explicit is not None:
        tool_mode = 1 if explicit == "1" else 0
    else:
        tool_mode = 1 if _DFLY_TOOL_TRIGGER_RE.search(prompt) else 0
    return {
        "request_id": entry.get("request_id", ""),
        "session_id": entry.get("session_id", ""),
        "channel": entry.get("channel", ""),
        "actor": entry.get("actor", ""),
        "variant": entry.get("variant", ""),
        "tool_mode": tool_mode,
        "prompt": prompt,
        "sql_wizard_table": _sql_wizard_table(entry.get("sql_wizard", "")),
        "submitted_at": _as_float(entry.get("submitted_at")),
    }


def _json_field(raw: str, empty):
    """One JSON-encoded stream field (see choreo._stream_value), or `empty`."""
    try:
        value = json.loads(raw) if raw else empty
    except Exception:
        return empty
    return value if isinstance(value, type(empty)) else empty


def _response_fields(entry: dict) -> dict:
    refs = [r for r in _json_field(entry.get("tool_log_refs", ""), []) if isinstance(r, dict)]
    path = entry.get("path", "")
    # The cache is checked on exactly the turns that end in one of these two
    # paths, in both graphs, so the path alone says whether it hit.
    cache = "hit" if path == "cache_hit" else "miss" if path == "chat_llm" else ""
    return {
        "request_id": entry.get("request_id", ""),
        "session_id": entry.get("session_id", ""),
        "variant": entry.get("variant", ""),
        "outcome": entry.get("outcome", "ok"),
        "reply": entry.get("reply", ""),
        "error": entry.get("error", ""),
        "produced_at": _as_float(entry.get("produced_at")),
        "started_at": _as_float(entry.get("started_at")),
        "path": path,
        "cache": cache,
        "cache_distance": _as_float(_json_field(entry.get("cache", ""), {}).get("distance")) if cache == "hit" else 0.0,
        "tool_calls": len(refs),
        "tool_failures": sum(1 for r in refs if not r.get("success")),
        "tools": ",".join(sorted({str(r["tool"]) for r in refs if r.get("tool")})),
        "tokens": int(_as_float(entry.get("tokens"))),
    }


async def ensure_index(redis_client) -> None:
    """Create idx_audit, or rebuild it when this build's AUDIT_SCHEMA differs
    from the live one (see agent.ensure_index), once per process.

    A failure is logged rather than raised: a missing search module should
    degrade to unindexed-but-still-written documents, not stop the loop.
    """
    global _index_ready
    if _index_ready:
        return
    try:
        await agent_ensure_index(redis_client, AsyncSearchIndex(AUDIT_SCHEMA, redis_client=redis_client))
    except Exception as e:
        _log(f"{AUDIT_INDEX_NAME} not ensured ({e})")
    _index_ready = True


async def _embed(vectorizer: HFTextVectorizer, text: str) -> list[float]:
    """agent.py's _embed, as a JSON array instead of packed float32 bytes --
    a VECTOR field on an ON JSON index takes a plain list of numbers. Run in an
    executor for the same reason agent.py does it: the model call is CPU-bound
    and would otherwise stall every other coroutine on the shared loop."""
    loop = asyncio.get_running_loop()
    raw = await loop.run_in_executor(None, lambda: vectorizer.embed(text))
    return [float(x) for x in raw]


async def _read_doc(redis_client, key: str) -> dict:
    raw = await redis_client.execute_command("JSON.GET", key, "$")
    if not raw:
        return {}
    # redis-py's RESP3 response callback for JSON.GET auto-parses the reply into
    # a native list/dict on some server+protocol combos, a raw JSON string on
    # others (same shape surprise as the hybrid_search VSIM parser) -- handle both.
    parsed = raw if isinstance(raw, (list, dict)) else json.loads(_decode(raw))
    return parsed[0] if parsed else {}


async def _apply(redis_client, vectorizer: HFTextVectorizer, fields: dict) -> None:
    """Fold one stream event into this request_id's document.

    Read-modify-write of the whole document, with no lock and no optimistic
    retry, because run_auditor is a single consumer by design: no second writer
    for one request_id exists to race with (module docstring, point 1).
    """
    key = choreo.audit_doc_key(fields["request_id"])
    # Only fields this event actually carries are merged. Nothing in this schema
    # uses a falsy value to mean anything but "absent" -- "" is an unset string,
    # 0.0 an unset timestamp, and tool_mode 0 is the default anyway -- so
    # dropping them is what makes the merge total: a backfilled entry written
    # before some field existed can no longer blank what the other side already
    # filled in, whichever order the two events arrive in.
    known = {k: v for k, v in fields.items() if v}
    doc = {**_DOC_DEFAULTS, **await _read_doc(redis_client, key), **known}

    if doc["submitted_at"] and doc["produced_at"]:
        doc["latency_ms"] = int((doc["produced_at"] - doc["submitted_at"]) * 1000)
    if doc["submitted_at"] and doc["started_at"]:
        doc["queue_ms"] = int((doc["started_at"] - doc["submitted_at"]) * 1000)
    if doc["started_at"] and doc["produced_at"]:
        doc["run_ms"] = int((doc["produced_at"] - doc["started_at"]) * 1000)
    if doc["prompt"] and PROMPT_VECTOR_PATH not in doc:
        doc[PROMPT_VECTOR_PATH] = await _embed(vectorizer, doc["prompt"])
    if doc["reply"] and REPLY_VECTOR_PATH not in doc:
        doc[REPLY_VECTOR_PATH] = await _embed(vectorizer, doc["reply"])

    await redis_client.execute_command("JSON.SET", key, "$", json.dumps(doc))
    # Re-expired on every write, not just the first, so a document's clock runs
    # from its last update. These must not accumulate forever the way the raw
    # request/response streams currently do -- that unbounded growth is a known,
    # separately-tracked gap, and copying it here would double it.
    await redis_client.expire(key, TOOL_LOG_TTL_SECONDS)


async def run_auditor(
    redis_client,
    vectorizer: HFTextVectorizer,
    *,
    consumer_name: Optional[str] = None,
    idle_poll_s: float = 1.0,
    block_ms: int = 2000,
    batch: int = 10,
) -> NoReturn:
    """Read every active session's request and response streams under
    `cg_auditor` and keep the audit documents current. Never returns.

    Shaped after choreo.run_agent_worker rather than sharing its body: that
    function reads one stream family under one group and hands each entry to one
    handler, while this reads two families whose entries mean different things.
    Its loop is shipped, live-verified code; a second caller is not worth
    reworking it for. What is shared is what was already safe to share -- the
    stream-key helpers, the active-session set, _ensure_group's BUSYGROUP
    idempotency, and its blocking-read ceiling.

    `_ensure_group` creates at id 0, so the first run after this ships replays
    both streams from the beginning and backfills documents for calls that
    predate the auditor. Later restarts resume from the stored cursor.

    A handler that raises leaves its entry unacked in `cg_auditor`'s
    pending-entries list and is logged, matching run_agent_worker exactly;
    nothing re-dispatches it yet.
    """
    consumer = consumer_name or f"{socket.gethostname()}:{os.getpid()}:auditor"
    # The same ceiling run_agent_worker clamps to. Read from choreo rather than
    # re-derived from REDIS_SOCKET_TIMEOUT so the two cannot drift apart (see
    # choreo's module docstring, points 1 and 2).
    block_ms = min(block_ms, int(choreo._BLOCK_SLICE_S * 1000))
    # Streams already carrying CG_AUDITOR; cleared on a failed pass, as in
    # run_agent_worker.
    grouped: set[str] = set()
    while True:
        try:
            await ensure_index(redis_client)
            session_ids = {
                _decode(s)
                for registry in (choreo.ACTIVE_SESSIONS_KEY, choreo.MCP_ACTIVE_SESSIONS_KEY)
                for s in await redis_client.smembers(registry)
            }
            folders: dict[str, Callable[[dict], dict]] = {}
            for session_id in session_ids:
                folders[choreo.request_stream_key(session_id)] = _request_fields
                folders[choreo.response_stream_key(session_id)] = _response_fields
            for stream_key in folders:
                if stream_key not in grouped:
                    await choreo._ensure_group(redis_client, stream_key, CG_AUDITOR)
                    grouped.add(stream_key)
            if not folders:
                await asyncio.sleep(idle_poll_s)
                continue
            reply = await redis_client.xreadgroup(
                CG_AUDITOR, consumer, streams={k: ">" for k in folders},
                count=batch, block=block_ms,
            )
            for stream_key, entries in (reply or []):
                stream_key = _decode(stream_key)
                fold = folders[stream_key]
                for entry_id, raw_fields in entries:
                    entry_id = _decode(entry_id)
                    entry = {_decode(k): _decode(v) for k, v in raw_fields.items()}
                    if not entry.get("request_id"):
                        # Nothing to file it under and nothing that could ever
                        # change that, so ack it rather than leaving a permanent
                        # resident in the pending-entries list.
                        _log(f"entry {entry_id} in {stream_key} has no request_id, skipped")
                        await redis_client.xack(stream_key, CG_AUDITOR, entry_id)
                        continue
                    try:
                        await _apply(redis_client, vectorizer, fold(entry))
                    except Exception as e:
                        _log(f"request {entry.get('request_id')} from {stream_key} failed, left pending in {CG_AUDITOR}: {e}")
                        continue
                    await redis_client.xack(stream_key, CG_AUDITOR, entry_id)
        except Exception as e:
            _log(f"pass failed: {e}")
            grouped.clear()
            await asyncio.sleep(idle_poll_s)
