# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""
Generic due-job engine over one Dragonfly sorted set plus one hash per job.
Knows nothing about what any job means -- callers register handlers by `kind`.

A job is a state machine: pending -> running -> done | failed, with
running -> pending on retry. Two structures carry it:

1. SCHEDULER_DUE_KEY, a sorted set whose member is the job_id and whose score
   is the run_at epoch second. Membership here is the *operative* authority
   for "claimable"; the hash's `status` field is descriptive, for humans and
   the librarian UI. That split is why rescheduling is just a ZADD on an
   existing member -- the score moves, no second write has to agree with it.

2. SCHEDULER_JOB_KEY_PREFIX + job_id, a plain hash holding kind, status,
   attempts, payload, run_at, created_at, last_error. No TTL: a job record is
   a durable log of work this deployment decided to do, so it follows the
   decision ledger's no-expiry convention (settings.py DECISION_KEY_PREFIX)
   rather than the tool log's TOOL_LOG_TTL_SECONDS.

Separately, every claim and every success also appends one JSON-lines record
(job_id, ts, status) to SCHEDULER_JOB_LOG_FILE, a plain local file outside
Dragonfly entirely -- so a job actually starting and finishing is checkable
even when the store is the thing under suspicion.

The claim in `claim_due` is one EVAL rather than a read-then-remove because
the ZREM has to happen in the same atomic step as the ZRANGEBYSCORE -- that,
and nothing else, is what makes double-claiming impossible when more than one
process or tick is live. Three things about it were verified against a live
Dragonfly 1.39.0 instance before this module was written, because getting any
of them wrong silently duplicates or drops work:

1. The script succeeds on its very first EVAL, repeatedly. It does NOT trip
   the undeclared-key quirk documented in mcp/src/dfly_mcp/tools/lua.py --
   that quirk hits scripts touching keys outside their declared KEYS list, and
   this one only ever touches KEYS[1].

2. `LIMIT 0 <n>` inside ZRANGEBYSCORE is honored: with 3 jobs due and a limit
   of 2, exactly 2 came back and the third stayed in the set for the next tick.

3. An empty due set returns an empty array, not nil, so the `#due == 0` guard
   and the caller's list handling both see the same shape.

Known gap, accepted for v1 and deliberately not fixed here: a job whose
process dies while it is `status=running` is orphaned. It is already off the
due set (claimed), so nothing will ever pick it up again and its hash sits at
`running` forever. A future phase can sweep for stale `running` hashes at
startup and ZADD them back; there is no sweep today.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Awaitable, Callable

from settings import (
    SCHEDULER_CLAIM_LIMIT,
    SCHEDULER_DUE_KEY,
    SCHEDULER_JOB_KEY_PREFIX,
    SCHEDULER_JOB_LOG_FILE,
    SCHEDULER_MAX_ATTEMPTS,
    TOOL_CALL_STDOUT_LOG,
)

# Attempt number -> seconds to wait before the retry; the last entry applies to
# any attempt past the end of the table. Kept as plain code rather than a
# setting on purpose: the shape of the backoff curve is an implementation
# detail of this engine, not something a deployment tunes per environment.
_RETRY_BACKOFF_SECONDS: dict[int, int] = {1: 30, 2: 300, 3: 1800}

# ZREM in the same script as the range read is the whole point -- see the
# module docstring. KEYS[1] is the due set, ARGV[1] is "now", ARGV[2] the limit.
_CLAIM_SCRIPT = """
local due = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, ARGV[2])
if #due == 0 then return {} end
redis.call('ZREM', KEYS[1], unpack(due))
return due
"""


def _decode(v: Any) -> str:
    return v.decode() if isinstance(v, bytes) else v


def _job_key(job_id: str) -> str:
    return f"{SCHEDULER_JOB_KEY_PREFIX}{job_id}"


def _log(msg: str) -> None:
    if TOOL_CALL_STDOUT_LOG:
        print(f"\n\n[scheduler] {msg}\n", flush=True)


def _backoff_for(attempt: int) -> int:
    return _RETRY_BACKOFF_SECONDS.get(attempt, _RETRY_BACKOFF_SECONDS[max(_RETRY_BACKOFF_SECONDS)])


def _write_job_event(job_id: str, status: str) -> None:
    """Append one JSON-lines record to SCHEDULER_JOB_LOG_FILE -- a plain local
    file, independent of Dragonfly, so a job's start/completion is visible even
    if the store itself is what's having trouble. Never raises: a full disk or
    a permissions error here must not take down the scheduler over a log line."""
    record = {"job_id": job_id, "ts": time.time(), "status": status}
    try:
        with open(SCHEDULER_JOB_LOG_FILE, "a") as f:
            f.write(json.dumps(record) + "\n")
    except Exception as e:
        _log(f"could not write job event to {SCHEDULER_JOB_LOG_FILE}: {e}")


async def schedule(redis_client, job_id: str, kind: str, run_at: float, payload: dict) -> None:
    """Create or reschedule a job, idempotently -- calling this twice with the
    same job_id leaves exactly one job due at the later run_at, never two.

    Reusing a job_id resets status to pending and attempts to 0 unconditionally:
    a fresh schedule call means "there is new work due at this time", which is
    a different claim from "retry what failed before", so carrying the old
    attempt count forward would let an unrelated earlier failure exhaust the
    retry budget of work that has not been tried yet. Only created_at survives
    a reschedule (HSETNX), because that is the one field describing when this
    job_id first existed rather than what it is due to do now.

    Sliding an idle timer forward is the same call: pass a later run_at and the
    ZADD rewrites the member's score in place.
    """
    key = _job_key(job_id)
    now = time.time()
    pipe = redis_client.pipeline()
    pipe.hset(key, mapping={
        "kind": kind,
        "status": "pending",
        "attempts": 0,
        "payload": json.dumps(payload),
        "run_at": run_at,
        "last_error": "",
    })
    pipe.hsetnx(key, "created_at", now)
    pipe.zadd(SCHEDULER_DUE_KEY, {job_id: run_at})
    await pipe.execute()


async def cancel(redis_client, job_id: str) -> None:
    """Forget a job entirely. A job_id that was never scheduled, or was already
    claimed off the due set, is not an error -- callers cancel as a "make sure
    this doesn't fire" guard and would otherwise all need the same try/except.
    """
    pipe = redis_client.pipeline()
    pipe.zrem(SCHEDULER_DUE_KEY, job_id)
    pipe.delete(_job_key(job_id))
    await pipe.execute()


async def claim_due(redis_client, limit: int) -> list[str]:
    """Atomically take up to `limit` job_ids whose run_at has passed, removing
    them from the due set in the same step so no second caller can see them.

    The follow-up HSET status=running is an ordinary unguarded write, which is
    safe precisely because the claim already happened: only the one caller
    holding that job_id can reach this line for it.
    """
    now = time.time()
    raw = await redis_client.eval(_CLAIM_SCRIPT, 1, SCHEDULER_DUE_KEY, str(now), str(limit))
    job_ids = [_decode(v) for v in (raw or [])]
    if not job_ids:
        return []
    for job_id in job_ids:
        _write_job_event(job_id, "started")
    pipe = redis_client.pipeline()
    for job_id in job_ids:
        pipe.hset(_job_key(job_id), "status", "running")
    try:
        await pipe.execute()
    except Exception as e:
        # The EVAL already committed, so these ids are off the due set and
        # nothing else will ever hand them out again. `status` is descriptive
        # (see module docstring), so letting a failure to write it propagate
        # would trade a stale display field for silently dropped work. Return
        # them anyway and run them; the status simply stays at its old value.
        _log(f"claimed {len(job_ids)} job(s) but could not mark them running: {e}")
    return job_ids


async def mark_done(redis_client, job_id: str) -> None:
    """Terminal success. The hash stays behind as the durable record; the job
    is already off the due set from claim_due."""
    await redis_client.hset(_job_key(job_id), "status", "done")
    _write_job_event(job_id, "completed")


async def mark_failed_or_retry(redis_client, job_id: str, error: str) -> None:
    """Record a failed attempt, then either put the job back on the due set
    with a backoff delay or retire it as permanently failed.

    The attempt counter is incremented with HINCRBY and the *new* value decides,
    so the counter itself is the retry budget -- no caller has to track how many
    times it has already tried.

    The terminal branch ZREMs rather than merely declining to ZADD. Due-set
    membership is the operative authority for "claimable" (see module docstring),
    so writing status=failed while leaving the member behind would produce a job
    that claims forever and can never succeed. Normally claim_due already took
    it off and the ZREM is a no-op; it earns its place for the paths where the
    caller reached here without a claim.
    """
    key = _job_key(job_id)
    attempts = int(await redis_client.hincrby(key, "attempts", 1))
    if attempts <= SCHEDULER_MAX_ATTEMPTS:
        run_at = time.time() + _backoff_for(attempts)
        await redis_client.hset(key, mapping={
            "status": "pending",
            "run_at": run_at,
            "last_error": error,
        })
        await redis_client.zadd(SCHEDULER_DUE_KEY, {job_id: run_at})
    else:
        await redis_client.hset(key, mapping={"status": "failed", "last_error": error})
        await redis_client.zrem(SCHEDULER_DUE_KEY, job_id)


async def run_once(
    redis_client,
    handlers: dict[str, Callable[[dict], Awaitable[None]]],
    limit: int = SCHEDULER_CLAIM_LIMIT,
) -> int:
    """Claim the due jobs and run each one's handler. Returns how many were
    claimed this tick, which is 0 when nothing was due.

    Each job's dispatch *and* its own outcome-handling sit inside their own
    try/except, so neither a handler that raises nor a Redis error while
    recording that handler's outcome can stop the remaining claimed jobs from
    running. A kind with no registered handler is failed through the same retry
    path as any other error rather than being dropped: an unroutable job is
    usually a deployment that lost a handler, and silently discarding it would
    leave no trace anywhere that the work was skipped.
    """
    job_ids = await claim_due(redis_client, limit)
    for job_id in job_ids:
        try:
            key = _job_key(job_id)
            data = {_decode(k): _decode(v) for k, v in (await redis_client.hgetall(key)).items()}
            if "kind" not in data:
                # Cancelled in the window between this tick's claim and this
                # read. `schedule` always writes `kind`, so a record without one
                # is not a job at all -- it is the stub claim_due's own blind
                # HSET status=running left behind after the cancel deleted the
                # real hash. Delete it and move on. Routing it through
                # mark_failed_or_retry instead (the path an unknown kind takes
                # below) would HINCRBY the stub back into a kind-less zombie and
                # ZADD it onto the due set to retry its way to failed, undoing a
                # cancel the librarian explicitly asked for.
                await redis_client.delete(key)
                continue
            kind = data["kind"]
            handler = handlers.get(kind)
            if handler is None:
                raise LookupError(f"no handler registered for kind {kind!r}")
            payload = json.loads(data.get("payload") or "{}")
            await handler(payload)
        except Exception as e:
            _log(f"job {job_id} failed: {e}")
            try:
                await mark_failed_or_retry(redis_client, job_id, str(e))
            except Exception as e2:
                _log(f"job {job_id} could not record its failure: {e2}")
            continue
        try:
            await mark_done(redis_client, job_id)
        except Exception as e:
            _log(f"job {job_id} succeeded but could not be marked done: {e}")
    return len(job_ids)


async def run_forever(
    redis_client,
    handlers: dict[str, Callable[[dict], Awaitable[None]]],
    poll_interval: float,
) -> None:
    """Poll for due jobs until the process ends. Never returns.

    The outer try/except earns its place as much as run_once's per-job one: a
    transient connection error raised by claim_due itself is outside any job's
    handler, so without this the first Redis hiccup would end the loop for the
    lifetime of the process with nothing but a traceback on a background task
    nobody is awaiting.
    """
    while True:
        try:
            await run_once(redis_client, handlers)
        except Exception as e:
            _log(f"tick failed: {e}")
        await asyncio.sleep(poll_interval)
