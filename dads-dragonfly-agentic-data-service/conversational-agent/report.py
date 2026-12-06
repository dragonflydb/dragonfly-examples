# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""
Usage report for the data librarian: what the audit trail, tool log, decision
ledger, ops counters and workaround counters say about where the deployment can
improve, broken down by door (browser, api, inbound_mcp) and by answer path
(how the chat node produced each reply -- see agent._run_tool_chat).

build_report reads only what is already in Dragonfly and returns plain JSON.
Every number is computed here, not by a model; `recommend` is the one optional
LLM pass, and it only reads the finished report. Dragonfly's FT.AGGREGATE has
no QUANTILE reducer, so documents are fetched with FT.SEARCH and aggregated in
Python -- a window of at most a year (TOOL_LOG_TTL_SECONDS) is small enough for that.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

import choreo
from agent import OPS_COUNTS_KEY, WORKAROUND_COUNTS_KEY, _split_think_block
from settings import (
    AUDIT_INDEX_NAME,
    CACHE_DISTANCE_THRESHOLD,
    DECISION_KEY_PREFIX,
    DFLY_TOOL_MAX_ROUNDS,
    EXEMPLAR_KEY_PREFIX,
    INDEX_NAMESPACE,
    REPORT_KEY_PREFIX,
    REPORTS_INDEX_KEY,
    TOOL_LOG_INDEX_NAME,
)

_PAGE = 1000
_AUDIT_FIELDS = ["channel", "tool_mode", "outcome", "actor", "prompt", "error", "latency_ms",
                 "cache", "cache_distance", "tool_calls", "tool_failures", "tokens", "submitted_at",
                 "session_id", "path", "started_at", "produced_at", "queue_ms", "run_ms", "sql_wizard_table"]

# Paths where the turn stopped to ask the user something instead of answering.
_ASK_PATHS = ("picker", "picker_error", "nudge", "cardinality_ask", "confirm_required", "scope_refusal")
_TOOL_LOOP_PATHS = ("tool_loop", "tool_gave_up", "tool_rounds_exhausted")
# A next prompt in the same session within this long of the reply, and this
# close to the prompt before it (cosine distance on the audit prompt vectors),
# is the same question asked again: the reply didn't land.
_REASK_WINDOW_S = 300
_REASK_MAX_DISTANCE = 0.25
# An ask with no further turn in its session within this long was abandoned.
_FOLLOWUP_WINDOW_S = 900


def _s(v: Any) -> str:
    return v.decode() if isinstance(v, bytes) else str(v)


def _num(v: Any) -> float:
    try:
        return float(_s(v))
    except (TypeError, ValueError):
        return 0.0


async def _search(redis_client, index: str, query: str, fields: list[str]) -> list[dict]:
    """Every matching document's `fields`, plus its key as `_key`, paging past
    FT.SEARCH's result cap."""
    docs, offset = [], 0
    while True:
        res = await redis_client.execute_command(
            "FT.SEARCH", index, query, "LIMIT", offset, _PAGE, "RETURN", len(fields), *fields,
        )
        rows = res[1:]
        for i in range(1, len(rows), 2):
            raw = rows[i]
            pairs = raw.items() if isinstance(raw, dict) else zip(raw[::2], raw[1::2])
            docs.append({"_key": _s(rows[i - 1]), **{_s(k): _s(v) for k, v in pairs}})
        offset += _PAGE
        if offset >= int(res[0]):
            return docs


def _error_text(raw: str) -> str:
    """The message inside an MCP content-block list ([{"type": "text", "text": ...}]),
    which is how a FastMCP tool error reaches the tool log."""
    try:
        blocks = json.loads(raw)
        return " ".join(b.get("text", "") for b in blocks if isinstance(b, dict)) or raw
    except (ValueError, TypeError, AttributeError):
        return raw


def _pct(values: list[float], q: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    return int(ordered[min(len(ordered) - 1, int(q * len(ordered)))])


def _route(doc: dict) -> str:
    return f"{doc.get('channel') or 'unknown'} · {doc.get('path') or 'unrecorded'}"


def _rate(n: float, d: float) -> float:
    return round(n / d, 3) if d else 0.0


def _group_stats(docs: list[dict], total: int) -> dict:
    """The per-door and per-path row. Queue and run times only come from
    documents written after the worker began stamping started_at."""
    latencies = [_num(d.get("latency_ms")) for d in docs if _num(d.get("latency_ms"))]
    split = [d for d in docs if _num(d.get("started_at"))]
    queue = [_num(d.get("queue_ms")) for d in split]
    run = [_num(d.get("run_ms")) for d in split]
    detailed = [d for d in docs if "tool_calls" in d]
    errors = sum(1 for d in docs if d.get("outcome") != "ok")
    return {
        "calls": len(docs), "share": _rate(len(docs), total), "errors": errors,
        "error_rate": _rate(errors, len(docs)),
        "p50_ms": _pct(latencies, 0.5), "p95_ms": _pct(latencies, 0.95),
        "queue_p95_ms": _pct(queue, 0.95), "run_p50_ms": _pct(run, 0.5), "run_p95_ms": _pct(run, 0.95),
        "avg_tokens": int(sum(_num(d.get("tokens")) for d in detailed) / len(detailed)) if detailed else 0,
        "avg_tool_calls": round(sum(_num(d.get("tool_calls")) for d in detailed) / len(detailed), 1) if detailed else 0.0,
    }


async def _ops_counts(redis_client, since: float) -> dict[str, int]:
    """agent.count_op's day-bucketed counters, summed over the days in the window."""
    first_day = time.strftime("%Y-%m-%d", time.gmtime(since))
    totals: dict[str, int] = defaultdict(int)
    for field, value in (await redis_client.hgetall(OPS_COUNTS_KEY)).items():
        day, _, name = _s(field).partition("|")
        if day >= first_day:
            totals[name] += int(_num(value))
    return totals


def _cosine_distance(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return 1.0 - dot / norm if norm else 1.0


async def _prompt_vectors(redis_client, keys: list[str]) -> dict[str, list[float]]:
    """The auditor's stored prompt embeddings for `keys`. A document whose
    prompt hasn't been embedded yet is simply missing from the result."""
    vectors: dict[str, list[float]] = {}
    for i in range(0, len(keys), 200):
        chunk = keys[i:i + 200]
        raw = await redis_client.execute_command("JSON.MGET", *chunk, "$.prompt_vector")
        for key, value in zip(chunk, raw):
            parsed = json.loads(_s(value)) if value else []
            if parsed and parsed[0]:
                vectors[key] = parsed[0]
    return vectors


def _next_turns(finished: list[dict]) -> list[tuple[dict, dict | None]]:
    """Each finished turn paired with the next turn in its session (or None)."""
    by_session: dict[str, list[dict]] = defaultdict(list)
    for d in finished:
        by_session[d.get("session_id") or ""].append(d)
    pairs = []
    for docs in by_session.values():
        docs.sort(key=lambda d: _num(d.get("submitted_at")))
        pairs.extend(zip(docs, [*docs[1:], None]))
    return pairs


async def _reasks(redis_client, pairs: list[tuple[dict, dict | None]]) -> list[tuple[dict, dict]]:
    """The (turn, follow-up) pairs where the follow-up asks the same question
    again. A turn on an ask path is left out: its follow-up was asked for."""
    candidates = [
        (a, b) for a, b in pairs
        if b is not None and a.get("path") not in _ASK_PATHS
        and _num(b.get("submitted_at")) - _num(a.get("produced_at")) <= _REASK_WINDOW_S
    ]
    vectors = await _prompt_vectors(redis_client, sorted({d["_key"] for pair in candidates for d in pair}))
    return [
        (a, b) for a, b in candidates
        if a["_key"] in vectors and b["_key"] in vectors
        and _cosine_distance(vectors[a["_key"]], vectors[b["_key"]]) <= _REASK_MAX_DISTANCE
    ]


# ── Storage by user ──────────────────────────────────────────────────────────
# Every per-user key, matched by name after the namespace is stripped (older
# deployments wrote some of these without it, and langgraph's write_keys_zset
# never has it). A rule's category of None means the stored document decides
# it (memories). `owner` names how to find the user when the key name doesn't:
# "store" reads the memory's namespace, "user_id" a hash field, "audit" the
# audit row's actor. `vector` marks keys that hold an embedding.
_STORAGE_RULES = [
    # (pattern, category, owner, vector)
    (re.compile(r"^account:(?P<user>.+)$"), "Account", None, False),
    (re.compile(r"^(?:checkpoint|checkpoint_write|checkpoint_latest|write_keys_zset):(?P<session>[^:]+):"), "Sessions", None, False),
    (re.compile(r"^session:(?P<session>[^:]+):"), "Sessions", None, False),
    (re.compile(r"^scheduler:job:idle_consolidate:(?P<user>[^:]+):(?P<session>.+)$"), "Sessions", None, False),
    (re.compile(r"^cardinality_override:(?P<user>[^:]+):(?P<session>.+)$"), "Sessions", None, False),
    (re.compile("^" + re.escape(EXEMPLAR_KEY_PREFIX) + r"(?P<session>.+)$"), "Sessions", None, False),
    (re.compile(r"^store:"), None, "store", False),
    (re.compile(r"^store_vectors:"), None, "store", True),
    (re.compile(r"^llm_semantic_cache:(?!resp:)"), "Cached interactions", "user_id", True),
    (re.compile(r"^toollog:"), "Tool log", "user_id", True),
    (re.compile(r"^audit:"), "Audit trail", "audit", True),
]
_TYPE_NAMES = {"ReJSON-RL": "json"}
_CATEGORY_ORDER = ["Account", "Sessions", "Facts", "Preferences", "Summaries", "Other memories",
                   "Cached interactions", "Tool log", "Audit trail"]
_PIPELINE_CHUNK = 1000


def _memory_category(prefix: str, key: str) -> tuple[str | None, str | None, str | None]:
    """(user, session, category) for a store document in namespace `prefix`
    ("user.<id>.long_term", "user.<id>.session.<sid>", "user.<id>.sessions_index").
    Keys are written as <session>_fact_<ts>_<i>, _pref_ or _summary_ (see
    agent.extract_and_store); a leading "_" marks a session setting."""
    parts = prefix.split(".")
    if len(parts) < 3 or parts[0] != "user":
        return None, None, None
    user = parts[1]
    if parts[2] == "sessions_index":
        return user, key, "Sessions"
    session = parts[3] if parts[2] == "session" and len(parts) > 3 else None
    if key.startswith("_"):
        return user, session, "Sessions"  # _dataset_selection, _shared_memory_opt_in
    for marker, category in (("_fact_", "Facts"), ("_pref_", "Preferences"), ("_summary_", "Summaries")):
        if marker in f"_{key}":
            return user, session, category
    return user, session, "Other memories"


def _json_paths(raw: Any) -> dict:
    """JSON.GET with several paths answers {"$.a": [v], ...}; first values."""
    try:
        doc = json.loads(_s(raw))
    except (TypeError, ValueError):
        return {}
    return {path[2:]: vals[0] for path, vals in doc.items() if vals}


async def user_storage(redis_client, top_n: int = 3) -> dict:
    """Bytes and keys held for each user, by category and Dragonfly type, for
    the `top_n` users holding the most. One SCAN over the whole keyspace, then
    pipelined TYPE, MEMORY USAGE and owner lookups for the keys that match a
    rule. Keys tied only to a session are credited to the session's owner,
    learned from every key that names both."""
    candidates = []
    scanned = 0
    cursor = 0
    while True:
        cursor, keys = await redis_client.scan(cursor, count=10000)
        scanned += len(keys)
        for raw in keys:
            key = _s(raw)
            name = key[len(INDEX_NAMESPACE):] if key.startswith(INDEX_NAMESPACE) else key
            for pattern, category, owner, vector in _STORAGE_RULES:
                m = pattern.match(name)
                if m:
                    candidates.append((key, m.groupdict(), category, owner, vector))
                    break
        if int(cursor) == 0:
            break

    entries = []
    for start in range(0, len(candidates), _PIPELINE_CHUNK):
        chunk = candidates[start:start + _PIPELINE_CHUNK]
        pipe = redis_client.pipeline(transaction=False)
        for key, _, _, owner, _ in chunk:
            pipe.type(key)
            pipe.execute_command("MEMORY", "USAGE", key)
            if owner == "store":
                pipe.execute_command("JSON.GET", key, "$.prefix", "$.key")
            elif owner == "user_id":
                pipe.hmget(key, "user_id", "session_id")
            elif owner == "audit":
                pipe.execute_command("JSON.GET", key, "$.actor", "$.session_id")
        results = iter(await pipe.execute(raise_on_error=False))
        for key, groups, category, owner, vector in chunk:
            ktype, size = next(results), next(results)
            user, session = groups.get("user"), groups.get("session")
            if owner == "store":
                doc = _json_paths(next(results))
                user, session, category = _memory_category(doc.get("prefix") or "", doc.get("key") or "")
                if category is None:
                    continue  # system knowledge, not a user's
            elif owner == "user_id":
                fields = next(results)
                user, session = (_s(v) if v else None for v in fields) if isinstance(fields, list) else (None, None)
            elif owner == "audit":
                doc = _json_paths(next(results))
                user, session = doc.get("actor"), doc.get("session_id")
            if isinstance(ktype, Exception) or isinstance(size, Exception) or size is None:
                continue  # expired between the scan and the lookup
            type_name = _TYPE_NAMES.get(_s(ktype), _s(ktype))
            entries.append({"user": user or None, "session": session or None, "category": category,
                            "type": f"{type_name} + vector" if vector else type_name, "bytes": int(size)})

    session_owner = {e["session"]: e["user"] for e in entries if e["user"] and e["session"]}
    per_user: dict[str, dict] = {}
    unattributed = {"keys": 0, "bytes": 0}
    for e in entries:
        user = e["user"] or session_owner.get(e["session"])
        if not user:
            unattributed["keys"] += 1
            unattributed["bytes"] += e["bytes"]
            continue
        u = per_user.setdefault(user, {"user": user, "keys": 0, "bytes": 0, "sessions": set(),
                                       "rows": defaultdict(lambda: {"keys": 0, "bytes": 0})})
        u["keys"] += 1
        u["bytes"] += e["bytes"]
        if e["session"]:
            u["sessions"].add(e["session"])
        row = u["rows"][(e["category"], e["type"])]
        row["keys"] += 1
        row["bytes"] += e["bytes"]

    top = sorted(per_user.values(), key=lambda u: -u["bytes"])[:top_n]
    return {
        "scanned_keys": scanned,
        "users_counted": len(per_user),
        "user_keys": sum(u["keys"] for u in per_user.values()),
        "user_bytes": sum(u["bytes"] for u in per_user.values()),
        "unattributed": unattributed,
        "top": [{
            "user": u["user"], "keys": u["keys"], "bytes": u["bytes"], "sessions": len(u["sessions"]),
            "rows": sorted(({"category": c, "type": t, **v} for (c, t), v in u["rows"].items()),
                           key=lambda r: (_CATEGORY_ORDER.index(r["category"]), -r["bytes"])),
        } for u in top],
    }


async def _unacked(redis_client) -> dict[str, int]:
    """Request entries a handler raised on, still in each door's
    pending-entries list (choreo never re-dispatches them)."""
    out = {}
    for registry, group in ((choreo.ACTIVE_SESSIONS_KEY, choreo.CG_AGENT),
                            (choreo.MCP_ACTIVE_SESSIONS_KEY, choreo.CG_MCP_AGENT)):
        total = 0
        for sid in await redis_client.smembers(registry):
            try:
                total += int((await redis_client.xpending(choreo.request_stream_key(_s(sid)), group))["pending"])
            except Exception:
                pass  # a stream or group not created yet holds nothing pending
        out[group] = total
    return out


async def build_report(redis_client, days: int, abandon_after_s: float) -> dict:
    """`abandon_after_s` is how long a door waits before giving up on a reply;
    a call still pending past it never reached its caller."""
    now = time.time()
    since = now - days * 86400
    calls = await _search(redis_client, AUDIT_INDEX_NAME, f"@submitted_at:[{since} +inf]", _AUDIT_FIELDS)
    finished = [d for d in calls if d.get("outcome") != "pending"]
    pending = [d for d in calls if d.get("outcome") == "pending"]
    # Documents audited before the detail fields existed have none of them, so
    # token and tool-call averages are taken over the documents that do.
    detailed = [d for d in finished if "tool_calls" in d]
    ops = await _ops_counts(redis_client, since)

    abandoned = [d for d in pending if now - _num(d.get("submitted_at")) > abandon_after_s]
    by_door: dict[str, list[dict]] = defaultdict(list)
    for d in finished:
        by_door[d.get("channel") or "unknown"].append(d)
    doors = []
    for door in sorted({*by_door, *(d.get("channel") or "unknown" for d in abandoned)}):
        docs = by_door.get(door, [])
        checked = [d for d in docs if d.get("cache") in ("hit", "miss")]
        doors.append({
            "door": door, **_group_stats(docs, len(finished)),
            "tool_use_rate": _rate(sum(1 for d in docs if _num(d.get("tool_calls"))), len(docs)),
            "cache_hit_rate": _rate(sum(1 for d in checked if d.get("cache") == "hit"), len(checked)),
            "abandoned": sum(1 for d in abandoned if (d.get("channel") or "unknown") == door),
        })

    by_path: dict[str, list[dict]] = defaultdict(list)
    for d in finished:
        by_path[d.get("path") or "unrecorded"].append(d)
    paths = sorted(({"path": p, **_group_stats(docs, len(finished))} for p, docs in by_path.items()),
                   key=lambda r: -r["calls"])

    backlog = {
        "pending": len(pending), "abandoned": len(abandoned),
        "oldest_pending_s": int(now - min(_num(d.get("submitted_at")) for d in pending)) if pending else 0,
        "unacked": await _unacked(redis_client),
    }

    pairs = _next_turns(finished)
    reask_pairs = await _reasks(redis_client, pairs)
    considered = [a for a, _ in pairs if a.get("path") not in _ASK_PATHS]
    reasked_by_path: dict[str, int] = defaultdict(int)
    for a, _ in reask_pairs:
        reasked_by_path[a.get("path") or "unrecorded"] += 1
    turns_by_path: dict[str, int] = defaultdict(int)
    for a in considered:
        turns_by_path[a.get("path") or "unrecorded"] += 1
    reasks = {
        "turns": len(considered), "reasks": len(reask_pairs), "rate": _rate(len(reask_pairs), len(considered)),
        "by_path": sorted(({"path": p, "turns": n, "reasks": reasked_by_path[p], "rate": _rate(reasked_by_path[p], n)}
                           for p, n in turns_by_path.items() if reasked_by_path[p]), key=lambda r: -r["rate"]),
        "examples": [{"path": a.get("path") or "unrecorded", "prompt": a.get("prompt", "")[:200],
                      "again": b.get("prompt", "")[:200]} for a, b in reask_pairs[-10:]],
    }

    checked = [d for d in finished if d.get("cache") in ("hit", "miss")]
    hits = [d for d in checked if d.get("cache") == "hit"]
    forgotten = ops.get("cache_forget:hit", 0)
    reasked_hits = reasked_by_path.get("cache_hit", 0)
    cache = {
        "checked": len(checked), "hits": len(hits),
        "hit_rate": _rate(len(hits), len(checked)),
        "avg_hit_distance": round(sum(_num(d.get("cache_distance")) for d in hits) / len(hits), 4) if hits else 0.0,
        "threshold": CACHE_DISTANCE_THRESHOLD,
        # Two separate signals that a hit was the wrong answer; one hit can
        # show both, so their sum is an upper bound.
        "forgotten_hits": forgotten, "reasked_hits": reasked_hits,
        "false_hit_rate": min(1.0, _rate(forgotten + reasked_hits, len(hits))),
    }

    loop_docs = [d for d in finished if d.get("path") in _TOOL_LOOP_PATHS]
    answered = [d for d in loop_docs if d.get("path") == "tool_loop"]
    tool_loop = {
        "turns": len(loop_docs),
        "answered_rate": _rate(len(answered), len(loop_docs)),
        "gave_up_rate": _rate(sum(1 for d in loop_docs if d.get("path") == "tool_gave_up"), len(loop_docs)),
        "rounds_exhausted_rate": _rate(sum(1 for d in loop_docs if d.get("path") == "tool_rounds_exhausted"), len(loop_docs)),
        "avg_tool_calls": round(sum(_num(d.get("tool_calls")) for d in answered) / len(answered), 1) if answered else 0.0,
        "avg_failed_calls": round(sum(_num(d.get("tool_failures")) for d in answered) / len(answered), 1) if answered else 0.0,
        "max_rounds": DFLY_TOOL_MAX_ROUNDS,
    }

    # confirm_required is followed up through the confirm_command route, not
    # another turn, so its abandonment comes from that route's counter.
    confirmations = sum(n for name, n in ops.items() if name.startswith("direct:api:confirm_command:"))
    friction = []
    for path in _ASK_PATHS:
        asks = [(a, b) for a, b in pairs if a.get("path") == path]
        if not asks:
            continue
        if path == "confirm_required":
            dropped = max(0, len(asks) - confirmations)
        else:
            dropped = sum(1 for a, b in asks
                          if b is None or _num(b.get("submitted_at")) - _num(a.get("produced_at")) > _FOLLOWUP_WINDOW_S)
        friction.append({"path": path, "calls": len(asks), "share": _rate(len(asks), len(finished)),
                         "abandoned": dropped, "abandon_rate": _rate(dropped, len(asks))})

    direct = sorted(({"door": name.split(":")[1], "call": ":".join(name.split(":")[2:]), "count": n}
                     for name, n in ops.items() if name.startswith("direct:")),
                    key=lambda r: (r["door"], -r["count"]))

    cost: dict[str, float] = defaultdict(float)
    for d in finished:
        cost[d.get("actor") or "unknown"] += _num(d.get("tokens"))
    top_cost = [{"actor": a, "tokens": int(t)} for a, t in sorted(cost.items(), key=lambda x: -x[1])[:10] if t]

    def brief(d: dict) -> dict:
        # None, not 0, for a document audited before the detail fields existed.
        detail = (lambda f: int(_num(d[f]))) if "tool_calls" in d else (lambda f: None)
        return {"route": _route(d), "latency_ms": int(_num(d.get("latency_ms"))),
                "tool_calls": detail("tool_calls"), "tokens": detail("tokens"),
                "outcome": d.get("outcome", ""), "error": d.get("error", "")[:300],
                "prompt": d.get("prompt", "")[:300], "submitted_at": _num(d.get("submitted_at"))}

    slowest = [brief(d) for d in sorted(finished, key=lambda d: -_num(d.get("latency_ms")))[:10]]
    failures = [brief(d) for d in sorted(finished, key=lambda d: -_num(d.get("submitted_at")))
                if d.get("outcome") != "ok" or _num(d.get("tool_failures"))][:15]

    tool_rows = await _search(redis_client, TOOL_LOG_INDEX_NAME, f"@ts:[{since} +inf]", ["tool", "success", "error"])
    tool_stats: dict[str, dict] = defaultdict(lambda: {"calls": 0, "failures": 0, "errors": defaultdict(int)})
    for t in tool_rows:
        stat = tool_stats[t.get("tool") or "unknown"]
        stat["calls"] += 1
        if t.get("success") != "1":
            stat["failures"] += 1
            stat["errors"][_error_text(t.get("error") or "")[:160]] += 1
    tools = sorted(({
        "tool": name, "calls": s["calls"], "failures": s["failures"],
        "failure_rate": round(s["failures"] / s["calls"], 3),
        "top_error": max(s["errors"], key=s["errors"].get) if s["errors"] else "",
    } for name, s in tool_stats.items()), key=lambda r: -r["failures"])

    shapes = []
    async for raw_key in redis_client.scan_iter(match=f"{DECISION_KEY_PREFIX}*", count=200):
        data = {_s(k): _s(v) for k, v in (await redis_client.hgetall(raw_key)).items()}
        if int(_num(data.get("corrections"))):
            shapes.append({"tool": data.get("tool", ""), "shape": data.get("shape", "")[:200],
                           "status": data.get("status", ""), "corrections": int(_num(data.get("corrections"))),
                           "confirmations": int(_num(data.get("confirmations")))})
    shapes.sort(key=lambda s: -s["corrections"])

    workarounds = {_s(k): int(_num(v)) for k, v in (await redis_client.hgetall(WORKAROUND_COUNTS_KEY)).items()}

    report = {
        "window": {"days": days, "since": since, "calls": len(calls), "finished": len(finished),
                   "detailed": len(detailed)},
        "doors": doors, "paths": paths, "backlog": backlog, "reasks": reasks, "cache": cache,
        "tool_loop": tool_loop, "friction": friction, "direct": direct,
        "tools": tools, "slowest": slowest, "failures": failures,
        "shapes": shapes[:10], "top_cost": top_cost, "workarounds": workarounds,
        "storage": await user_storage(redis_client),
    }
    report["findings"] = _findings(report)
    return report


def _findings(r: dict) -> list[str]:
    """Plain-language observations, each pointing at something a librarian or
    operator can change. Thresholds are deliberately conservative."""
    out = []
    for row in r["doors"]:
        if row["calls"] >= 10 and row["error_rate"] >= 0.05:
            out.append(f"{row['error_rate']:.0%} of {row['door']} calls failed ({row['errors']} of {row['calls']}). "
                       "The Failures table lists the prompts and errors.")
        # inbound_mcp runs one worker by design: it serves one stdio caller.
        if row["door"] != "inbound_mcp" and row["calls"] >= 10 and row["queue_p95_ms"] >= 5000:
            out.append(f"{row['door']} requests waited {row['queue_p95_ms'] / 1000:.0f}s at p95 for a free worker "
                       "before their turn started. Raising API_WORKER_COUNT in app.py shortens that wait.")
    for row in r["paths"]:
        if row["path"] in _TOOL_LOOP_PATHS and row["calls"] >= 5 and row["run_p95_ms"] >= 60000:
            out.append(f"{row['path']} turns take {row['run_p95_ms'] / 1000:.0f}s at p95 with "
                       f"{row['avg_tool_calls']} tool calls on average. Sample queries for the slow prompts, or a "
                       f"lower DFLY_TOOL_MAX_ROUNDS (now {DFLY_TOOL_MAX_ROUNDS}), shorten them.")
    b = r["backlog"]
    if b["abandoned"]:
        out.append(f"{b['abandoned']} request(s) never got an answer before their door stopped waiting. "
                   "The worker log for those request_ids says why.")
    for group, n in b["unacked"].items():
        if n:
            out.append(f"{n} request(s) are unacknowledged in {group}: the handler raised on them and nothing "
                       "retries them. XPENDING on the session request streams lists them.")
    q = r["reasks"]
    if q["turns"] >= 20 and q["rate"] >= 0.15:
        worst = q["by_path"][0] if q["by_path"] else None
        tail = f", most often after {worst['path']} answers ({worst['rate']:.0%})" if worst else ""
        out.append(f"Users asked the same question again after {q['rate']:.0%} of {q['turns']} answers{tail}. "
                   "The Re-asks table shows what they asked.")
    c = r["cache"]
    if c["checked"] >= 20 and c["hit_rate"] < 0.1:
        out.append(f"The semantic cache answered {c['hit_rate']:.0%} of {c['checked']} chat calls. If users repeat "
                   f"questions in different words, a looser CACHE_DISTANCE_THRESHOLD (now {c['threshold']}) or "
                   "sessions opting in to shared memory would raise it.")
    if c["hits"] >= 10 and c["false_hit_rate"] >= 0.1:
        out.append(f"Up to {c['false_hit_rate']:.0%} of {c['hits']} cache hits look wrong ({c['forgotten_hits']} "
                   f"forgotten, {c['reasked_hits']} asked again). A tighter CACHE_DISTANCE_THRESHOLD "
                   f"(now {c['threshold']}) trades some hits for fewer wrong ones.")
    t = r["tool_loop"]
    if t["turns"] >= 10 and t["answered_rate"] <= 0.75:
        out.append(f"The tool loop answered {t['answered_rate']:.0%} of {t['turns']} turns; it gave up on "
                   f"{t['gave_up_rate']:.0%} and ran out of rounds on {t['rounds_exhausted_rate']:.0%}. "
                   "Dataset descriptions and sample queries for the failing prompts help it find the data.")
    for f in r["friction"]:
        if f["calls"] >= 5 and f["abandon_rate"] >= 0.3:
            out.append(f"{f['abandon_rate']:.0%} of {f['calls']} {f['path']} turns were abandoned: the user never "
                       "followed up. That step costs more than it saves for those questions.")
    for t in r["tools"]:
        if t["calls"] >= 5 and t["failure_rate"] >= 0.3:
            out.append(f"{t['tool']} failed {t['failure_rate']:.0%} of {t['calls']} calls, most often with: "
                       f"\"{t['top_error']}\". A sample query or knowledge rule for that pattern guides the model.")
    for s in r["shapes"]:
        if s["corrections"] >= 2 and s["status"] != "librarian_approved":
            out.append(f"A {s['tool']} query shape was corrected {s['corrections']} times without librarian "
                       "approval. Confirming a working version in Sample Queries settles it.")
    w = r["workarounds"]
    if w.get("tool_turns", 0) >= 50:
        unused = sorted(k for k in ("malformed_tool_text", "json_to_verbatim", "deflection",
                                    "forced_round_retry", "relevance_nudge") if not w.get(k))
        if unused:
            out.append(f"Across {w['tool_turns']} tool-mode turns these workarounds never fired: "
                       f"{', '.join(unused)}. They are candidates for removal from agent.py.")
    if not r["window"]["calls"]:
        out.append("No audited calls in this window.")
    return out


# ── Saved reports ────────────────────────────────────────────────────────────

async def save_report(redis_client, result: dict, *, days: int, ai: bool, created_by: str) -> dict:
    """Keep a generated report for good: its JSON under REPORT_KEY_PREFIX + id
    (no TTL) and the id in REPORTS_INDEX_KEY scored by creation time. The id
    is the UTC creation time to the millisecond."""
    now = time.time()
    rid = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    doc = {"id": rid, "created_at": now, "created_by": created_by, "days": days, "ai": ai, "report": result}
    pipe = redis_client.pipeline(transaction=False)
    pipe.set(REPORT_KEY_PREFIX + rid, json.dumps(doc, default=str))
    pipe.zadd(REPORTS_INDEX_KEY, {rid: now})
    await pipe.execute()
    return {"id": rid, "created_at": now}


async def list_reports(redis_client, limit: int = 50) -> list[dict]:
    """Newest first: who made each saved report, when, over what window, and
    the headline numbers, without each report's full body."""
    ids = [_s(i) for i in await redis_client.zrevrange(REPORTS_INDEX_KEY, 0, limit - 1)]
    if not ids:
        return []
    raws = await redis_client.mget([REPORT_KEY_PREFIX + i for i in ids])
    out = []
    for raw in raws:
        if raw is None:
            continue  # its key was deleted by hand; the index entry is stale
        doc = json.loads(_s(raw))
        rep = doc.get("report") or {}
        out.append({"id": doc["id"], "created_at": doc["created_at"], "created_by": doc.get("created_by", ""),
                    "days": doc.get("days"), "ai": bool(doc.get("ai")),
                    "calls": (rep.get("window") or {}).get("calls", 0),
                    "findings": len(rep.get("findings") or []), "bytes": len(raw)})
    return out


async def get_report(redis_client, rid: str) -> dict | None:
    raw = await redis_client.get(REPORT_KEY_PREFIX + rid)
    return json.loads(_s(raw)) if raw is not None else None


# The pass is advice on top of numbers the librarian already has, so it is
# bounded in time (and, on a local vllm-style server, in length; see _ask)
# rather than allowed to hold the report hostage to a slow model.
_RECOMMEND_MAX_TOKENS = 2000
_RECOMMEND_TIMEOUT_S = 300


async def recommend(llm, report: dict) -> str:
    """One LLM pass over the finished report: prioritized, concrete actions."""
    examples = lambda rows: [{k: (v[:160] if isinstance(v, str) else v) for k, v in r.items()} for r in rows[:6]]
    digest = {
        "doors": report["doors"], "paths": report["paths"], "backlog": report["backlog"],
        "reasks": {k: v for k, v in report["reasks"].items() if k != "examples"},
        "tool_loop": report["tool_loop"], "friction": report["friction"],
        "cache": report["cache"], "tools": report["tools"][:8],
        "failures": examples(report["failures"]), "slowest": examples(report["slowest"]),
        "shapes": report["shapes"][:5], "findings": report["findings"],
    }
    try:
        msg = await asyncio.wait_for(_ask(llm, digest), _RECOMMEND_TIMEOUT_S)
    except asyncio.TimeoutError:
        return f"The model did not answer within {_RECOMMEND_TIMEOUT_S}s. The numbers above are complete without it."
    content = msg.content if isinstance(msg.content, str) else str(msg.content)
    answer = _split_think_block(content)[1].strip()
    if answer:
        return answer
    if (msg.response_metadata or {}).get("finish_reason") == "length":
        return "The model used its whole token budget before writing any recommendations."
    return "The model returned no recommendations."


async def _ask(llm, digest: dict):
    # settings.build_llm_kwargs sends max_tokens inside extra_body only for
    # vllm-style servers, where it overrides the plain field. Those servers also
    # take chat_template_kwargs, and without it a reasoning model spends the
    # whole budget thinking aloud before it reaches the answer.
    # Anywhere else (a hosted API) the cap is left alone: a reasoning model there
    # can't be told not to think, and its hidden reasoning counts against the
    # cap -- gpt-5-nano spent all 2000 tokens reasoning and returned nothing.
    # The timeout in recommend() still bounds the call.
    extra = dict(llm.extra_body or {})
    if "max_tokens" in extra:
        extra["max_tokens"] = _RECOMMEND_MAX_TOKENS
        extra["chat_template_kwargs"] = {"enable_thinking": False}
        llm = llm.model_copy(update={"extra_body": extra})
    return await llm.ainvoke([
        SystemMessage(content=(
            "You advise the operator of a data-question chatbot backed by Dragonfly. You are given a usage "
            "report computed from its audit trail. Write at most six recommendations, most valuable first. "
            "Each names the evidence (numbers or example prompts from the report) and one concrete action: "
            "a dataset description, a knowledge-base rule, a sample query, or a named setting. "
            "Do not invent data that is not in the report. Plain text, one numbered line per recommendation."
        )),
        HumanMessage(content=json.dumps(digest, default=str)),
    ])
