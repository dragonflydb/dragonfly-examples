# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""
Request/response dispatch over per-session Dragonfly streams (proposal §7).

A door (app.py's JSON API route, inbound_mcp.py's `ask`) submits a request onto
the stream its session owns and blocks on a reply list; a worker reads that
stream as part of that door's consumer group, runs the turn, and writes the
answer to both the response stream and the reply list. Three structures carry it:

1. A registry, a plain SET of session_ids -- ACTIVE_SESSIONS_KEY for the API
   door, MCP_ACTIVE_SESSIONS_KEY for the inbound MCP one. Dragonfly consumer
   groups are bound to one stream key each, so a worker cannot "subscribe to
   everything" -- this set is how a fixed worker pool discovers the current
   set of per-session stream keys without scanning the keyspace (§7.3). Each
   door gets its own registry and its own agent-side group (CG_AGENT,
   CG_MCP_AGENT) because the set is unfiltered and a pool claims whatever it
   finds there: a pool that could enumerate another door's sessions would run
   its own handler against turns belonging to a different process entirely.

2. `…:session:<id>:requests`, intent: claimed once by one member of the door's
   agent group, left in the pending-entries list when the handler fails.

3. `…:session:<id>:responses`, fact: append-only, many independent readers.
   `…:session:<id>:wait:<request_id>` is a short-lived list beside it carrying
   the identical JSON, purely so the one waiting caller can BLPOP instead of
   poll (§7.5). `…:session:<id>:result:<request_id>` is that same JSON again
   under a plain key with the same TTL, because the BLPOP destroys the list
   copy -- it is what a caller whose wait was interrupted reads instead.

Four things about the shared client (agent.py's RESILIENT_CONNECTION_ARGS)
shape the code here. All four were verified against a live Dragonfly 1.39.0
instance with redis-py 8.1.0 before this module was written, because getting
any of them wrong turns a working round-trip into a 500 on every real turn:

1. `socket_timeout` is 5s (settings.py REDIS_SOCKET_TIMEOUT) and redis-py does
   NOT extend it for blocking commands. `BLPOP key 8` on a list nothing is
   ever pushed to did not return None after 8s -- it raised
   redis.exceptions.TimeoutError after 21.4s, four attempts of 5s plus the
   backoff `retry_on_error` adds. A single `BLPOP key 600` would therefore
   blow up about 21s in, far short of any real LLM turn, and the caller's
   timeout branch would never run. `wait_for_response` issues a sequence of
   slices under that ceiling instead, and nothing is lost between them: RPUSH
   leaves the value on the list, so the next slice takes it immediately and an
   in-flight slice wakes on the push with no added latency. `_BLOCK_SLICE_S`
   derives from the same setting so a deployment that lowers the socket
   timeout cannot silently break this again.

2. `XREADGROUP`'s `block` is subject to the same ceiling: `block=8000` on an
   idle stream raised TimeoutError, while `block=4000` and `block=2000`
   returned empty at 4.0s and 2.0s. `block_ms` is clamped to the same derived
   slice rather than trusting its default to stay under the setting.

3. XGROUP CREATE on an existing group raises
   `redis.exceptions.ResponseError: BUSYGROUP Consumer Group name already
   exists`, so matching "BUSYGROUP" in the message is the idempotency test;
   anything else is re-raised.

4. `protocol` is pinned to RESP2 (settings.py REDIS_PROTOCOL, a compatibility
   requirement rather than a tuning knob), so XREADGROUP comes back as
   `[[b'<stream key>', [(b'<entry id>', {b'field': b'value'}), ...]], ...]` --
   the list shape, not RESP3's dict -- with both field names and values as
   bytes, so both are decoded.

Both streams are also read by `auditor.py` under its own consumer group,
`cg_auditor`, which folds each request/response pair into one searchable JSON
document. That is a second independent reader of the same facts, not a second
consumer of this module's work: `cg_agent`'s cursor is untouched by it.

Deliberate future scope, not oversights: nothing re-dispatches an entry left
in the pending-entries list. XAUTOCLAIM reclaim, dead-lettering, and the
triage service of §7.7 are a later phase, as is flow-step logging. A session
leaves ACTIVE_SESSIONS_KEY only when app.py's _delete_session removes it.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import time
import uuid
from typing import Any, Awaitable, Callable, NoReturn, Optional

from settings import INDEX_NAMESPACE, REDIS_SOCKET_TIMEOUT, TOOL_CALL_STDOUT_LOG

ACTIVE_SESSIONS_KEY = INDEX_NAMESPACE + "choreo:active_sessions"
CG_AGENT = "cg_agent"
MCP_ACTIVE_SESSIONS_KEY = INDEX_NAMESPACE + "choreo:mcp_active_sessions"
CG_MCP_AGENT = "cg_mcp_agent"
AUDIT_KEY_PREFIX = INDEX_NAMESPACE + "audit:"

# The longest any one blocking read here may ask for. Derived from the
# client's own socket timeout rather than hardcoded, so the two cannot drift
# apart -- see the module docstring, points 1 and 2.
_BLOCK_SLICE_S = max(1.0, REDIS_SOCKET_TIMEOUT - 1.0)


def _decode(v: Any) -> str:
    return v.decode() if isinstance(v, bytes) else v


def _log(msg: str) -> None:
    if TOOL_CALL_STDOUT_LOG:
        print(f"\n\n[choreo] {msg}\n", flush=True)


def _stream_value(v: Any) -> Any:
    """Flatten one response field into something XADD accepts. redis-py rejects
    `bool` outright (it special-cases the int subclass with a DataError), and a
    stream entry is flat, so a dict or list field is carried as its JSON."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (dict, list)):
        return json.dumps(v)
    return v


def request_stream_key(session_id: str) -> str:
    return f"{INDEX_NAMESPACE}session:{session_id}:requests"


def response_stream_key(session_id: str) -> str:
    return f"{INDEX_NAMESPACE}session:{session_id}:responses"


def response_wait_key(session_id: str, request_id: str) -> str:
    return f"{INDEX_NAMESPACE}session:{session_id}:wait:{request_id}"


def response_doc_key(session_id: str, request_id: str) -> str:
    return f"{INDEX_NAMESPACE}session:{session_id}:result:{request_id}"


def audit_doc_key(request_id: str) -> str:
    """The auditor's merged record of one call. Keyed on request_id alone, not
    on session_id too: it is the one identifier both streams carry, and a
    librarian searching the index has a request_id in hand long before a
    session_id (see auditor.py)."""
    return f"{AUDIT_KEY_PREFIX}{request_id}"


async def submit_request(
    redis_client,
    *,
    session_id: str,
    channel: str,
    actor: str,
    prompt: str,
    sql_wizard: Optional[dict] = None,
    variant: str = "control",
    active_sessions_key: str = ACTIVE_SESSIONS_KEY,
    tool_mode: Optional[bool] = None,
) -> str:
    """Accept one inbound call: register its session and append the request.
    Returns the request_id the caller waits on.

    `active_sessions_key` is the registry this door's sessions are discoverable
    through, defaulting to the API door's; a door whose turns must not be run by
    another door's worker pool passes its own (module docstring, point 1).

    `tool_mode` is written as a field only when a door passes one. The API door
    carries tool mode as a #DFLY-TOOL-ON sentinel inside the prompt text itself,
    and the auditor infers it from there; a door that has a real boolean and no
    sentinel has nothing for that inference to read, so it says so explicitly.

    Nothing here is caught. A door that cannot reach Dragonfly has not accepted
    the request at all, and swallowing that would turn a real outage into a
    silent 600-second wait for an answer no worker will ever be asked to produce.

    The SADD precedes the XADD because a worker that discovers the session a
    moment early simply reads an empty stream, where the reverse order can leave
    an entry sitting in a stream no consumer group is tracking yet.
    """
    request_id = str(uuid.uuid4())
    await redis_client.sadd(active_sessions_key, session_id)
    fields = {
        "request_id": request_id,
        "session_id": session_id,
        "channel": channel,
        "actor": actor,
        "prompt": prompt,
        "sql_wizard": json.dumps(sql_wizard) if sql_wizard else "",
        "variant": variant,
        "submitted_at": time.time(),
    }
    if tool_mode is not None:
        fields["tool_mode"] = _stream_value(tool_mode)
    await redis_client.xadd(request_stream_key(session_id), fields)
    return request_id


async def wait_for_response(
    redis_client, session_id: str, request_id: str, timeout: float
) -> Optional[dict]:
    """Block until this request's answer lands on its reply list, or `timeout`
    seconds pass. Returns the response doc, or None on timeout.

    The loop is not polling for its own sake: each pass is a genuine blocking
    BLPOP, just one short enough to come back before the client's socket
    timeout aborts it (module docstring, point 1).

    The last second of the window is given up rather than spent on a final
    sub-second slice. A door typically passes the same number of seconds it is
    itself willing to wait, and its own clock started first, so returning None
    a beat early is what lets it render its timeout answer instead of having
    its outer deadline fire on this call.
    """
    wait_key = response_wait_key(session_id, request_id)
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining < 1.0:
            return None
        popped = await redis_client.blpop([wait_key], timeout=min(_BLOCK_SLICE_S, remaining))
        if popped is not None:
            return json.loads(_decode(popped[1]))


async def get_response(
    redis_client, session_id: str, request_id: str
) -> Optional[dict]:
    """Read one answer back without consuming it, as many times as asked.

    This is the counterpart to wait_for_response for a caller that is no longer
    blocked -- its connection dropped, or it never waited. BLPOP destroys the
    reply list copy, so by the time a caller that *did* get its synchronous
    answer asks again, only the key written by publish_response is left.

    None means either "not answered yet" or "no such request_id was ever
    submitted", and nothing here distinguishes them. Telling them apart would
    need a record written at submit time that outlives the answer's TTL, which
    buys a caller nothing it can act on: the answer to both is to ask again
    before the window closes. The blocking route already treats its own timeout
    with exactly this much certainty.
    """
    raw = await redis_client.get(response_doc_key(session_id, request_id))
    return json.loads(_decode(raw)) if raw is not None else None


async def publish_response(
    redis_client, req: dict, *, outcome: str, timeout_s: float, **fields
) -> None:
    """Write one answer to both places it has to go, from one writer, so the
    durable record and the waiter's copy cannot drift apart."""
    doc = {
        "request_id": req["request_id"],
        "session_id": req["session_id"],
        "variant": req.get("variant", "control"),
        "outcome": outcome,
        "produced_at": time.time(),
        **fields,
    }
    await redis_client.xadd(
        response_stream_key(req["session_id"]),
        {k: _stream_value(v) for k, v in doc.items()},
    )
    # One serialization for both of the non-stream copies, so the answer a
    # waiter pops and the answer get_response reads back cannot differ. Neither
    # goes through _stream_value: only the flat stream entry above needs that
    # coercion, and a reader of this JSON needs its booleans and nested values
    # in their original shape.
    payload = json.dumps(doc)
    # The list is ephemeral delivery scaffolding only (§7.5); the stream entry
    # above is the durable record of this answer.
    wait_key = response_wait_key(req["session_id"], req["request_id"])
    await redis_client.rpush(wait_key, payload)
    await redis_client.expire(wait_key, int(timeout_s))
    # The same doc under a plain key the BLPOP above cannot consume, so a
    # caller whose connection dropped mid-wait can still fetch its answer
    # (get_response). The TTL deliberately matches the wait key's: this is
    # scoped to the original wait window, not an audit store -- indefinite
    # retention of every answer is the auditor's record (§9), a later phase.
    await redis_client.set(
        response_doc_key(req["session_id"], req["request_id"]), payload, ex=int(timeout_s)
    )


async def _ensure_group(redis_client, stream_key: str, group: str = CG_AGENT) -> None:
    """Create `group` on one stream if it isn't there yet. Defaults to
    `cg_agent`; auditor.py passes its own group name for the same streams.

    The group starts at 0, not $. A session's first request is SADDed and XADDed
    before any worker has seen the session exist, so a group created at $ would
    begin after that entry and never deliver it -- the first turn of every new
    session would hang. Starting at 0 only ever matters at genuine creation
    time: once the group exists this call hits BUSYGROUP and the stored cursor
    is left alone, so nothing is replayed across restarts.
    """
    try:
        await redis_client.xgroup_create(stream_key, group, id="0", mkstream=True)
    except Exception as e:
        if "BUSYGROUP" not in str(e):
            raise


async def run_agent_worker(
    redis_client,
    handler: Callable[[dict], Awaitable[None]],
    *,
    consumer_name: Optional[str] = None,
    idle_poll_s: float = 1.0,
    block_ms: int = 2000,
    batch: int = 10,
    active_sessions_key: str = ACTIVE_SESSIONS_KEY,
    group: str = CG_AGENT,
) -> NoReturn:
    """Read every active session's request stream and run `handler` on each
    entry until the process ends. Never returns.

    `active_sessions_key` and `group` default to the API door's pair, and a door
    that runs its own handler in its own process passes its own pair instead:
    the registry is what a pool can discover, so sharing one would have both
    pools claiming each other's turns (module docstring, point 1).

    An entry is acked only after its handler returns normally. A handler that
    raises leaves the entry in `group`'s pending-entries list, where it is
    visible to XPENDING and recoverable by a future triage service -- but today
    nothing re-dispatches it, so the raise is a durable record of a failure, not
    a retry.

    The outer try/except earns its place the way scheduler.run_forever's does: a
    connection error raised by SMEMBERS or XREADGROUP is outside any handler, so
    without it the first Dragonfly hiccup would end dispatch for the lifetime of
    the process with nothing but a traceback on a task nobody is awaiting. It
    logs rather than silently continuing even for a read timeout: block_ms is
    clamped under the socket timeout, so a timed-out blocking read means the
    store is wedged, which is the one thing an operator most needs to see.
    """
    consumer = consumer_name or f"{socket.gethostname()}:{os.getpid()}"
    block_ms = min(block_ms, int(_BLOCK_SLICE_S * 1000))
    # Streams this loop has already created `group` on, so steady-state passes
    # skip XGROUP CREATE. Cleared on any failed pass: a stream deleted out from
    # under the group fails XREADGROUP with NOGROUP, and the next pass recreates it.
    grouped: set[str] = set()
    while True:
        try:
            session_ids = [_decode(s) for s in await redis_client.smembers(active_sessions_key)]
            keys = [request_stream_key(s) for s in session_ids]
            for key in keys:
                if key not in grouped:
                    await _ensure_group(redis_client, key, group)
                    grouped.add(key)
            if not keys:
                await asyncio.sleep(idle_poll_s)
                continue
            reply = await redis_client.xreadgroup(
                group, consumer, streams={k: ">" for k in keys},
                count=batch, block=block_ms,
            )
            for stream_key, entries in (reply or []):
                stream_key = _decode(stream_key)
                for entry_id, raw_fields in entries:
                    entry_id = _decode(entry_id)
                    req = {_decode(k): _decode(v) for k, v in raw_fields.items()}
                    try:
                        await handler(req)
                    except Exception as e:
                        _log(f"request {req.get('request_id')} failed, left pending in {group}: {e}")
                        continue
                    await redis_client.xack(stream_key, group, entry_id)
        except Exception as e:
            _log(f"pass failed: {e}")
            grouped.clear()
            await asyncio.sleep(idle_poll_s)
