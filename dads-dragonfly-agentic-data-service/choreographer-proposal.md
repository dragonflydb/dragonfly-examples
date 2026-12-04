# Proposal: a Redis-Streams choreographer and auditor for this harness

## 1. What this is, in one paragraph

Today, a request from any client door (browser, JSON API, librarian dashboard, inbound MCP) is
handled by calling straight into the agent, in-process, on the one coroutine that happens to be
bridging that HTTP/stdio call — `_invoke()` (`app.py:793`), which calls a per-`user_id` cached
compiled LangGraph graph (`_get_compiled`, `app.py:584`) and blocks the caller until it returns.
If that coroutine dies mid-flight — a worker crash, a wedged tool call, a Dragonfly hiccup — the
request simply vanishes: no record it was ever received, nothing to recover, nothing to retry.
Internally, every step of that call — a tool call, a blocked write, a human confirming it, a
chat turn finishing — is either logged synchronously and inline (`_log_tool_use()`,
`agent.py:1788`, which runs two HFTextVectorizer embeddings in the critical path of every single
tool call) or not recorded at all (a plain no-tool chat turn leaves no trace anywhere).

This proposal replaces both of those direct-call paths with Dragonfly **Streams**. Two layers,
one underlying mechanism:

- **A dispatch layer**: every door submits a request as a stream entry *owned by that request's
  session*, instead of calling the agent directly. A pool of agent workers, subscribed to those
  streams as members of a consumer group, picks requests up, runs the existing `_invoke()` call
  unchanged, and publishes the result back — also durably, also as a stream entry. A **triage
  service** watches every session's pending-entries list so a request stuck behind a dead worker,
  or a response nobody ever delivered, gets recovered rather than silently lost.
- **An audit layer**: every step inside that call — tool calls, gate decisions, the request and
  response themselves — becomes an indexed JSON document in Dragonfly, queryable via the existing
  `sql_query` MCP tool and via `hybrid_search`, to answer real questions about efficacy, safety,
  tone/purpose alignment, reuse, and (because every request and its eventual response are now
  correlated, durable facts) **A/B comparison of different agent variants against the same
  traffic** — across every client channel.

Nothing about the existing request path's *decisions* changes. The write-confirmation gate, role
filtering, and dataset-scope checks keep deciding what runs, exactly as they do today, and
`_invoke()`'s own body is untouched. What changes is how a request reaches it, how its answer
gets back, and that every one of those decisions now also produces a durable, replayable fact.

## 2. Why Streams, and why not something simpler

- **Not Pub/Sub.** Pub/Sub has no persistence and no replay — a consumer that's down when a
  message publishes loses it forever, and a caller waiting for a reply has no way to recover one
  published while it wasn't listening. For a system whose whole point is "recoverable from
  disruption," that's disqualifying twice over: once for the audit trail, once for the request
  itself.
- **Not a new broker.** Dragonfly already does this natively (`XADD`/`XREADGROUP`/`XACK`/
  `XCLAIM`/`XAUTOCLAIM`, full consumer-group semantics with a per-group pending-entries list),
  on the same multi-threaded engine already running everything else in this harness. Adding
  Kafka or a separate queue would mean operating, monitoring, and keeping consistent a second
  system for a decoupling problem the store already solves.
- **Not a bigger version of `scheduler.py`.** The existing background job engine (one sorted
  set + one hash per job, atomic claim via a Lua `EVAL`) is a *work queue*: it answers "run this
  at time T," and its own docstring names the gap this proposal would otherwise inherit: "a job
  whose process dies while it is `status=running` is orphaned. It is already off the due set
  (claimed), so nothing will ever pick it up again... there is no sweep today." A stream's
  consumer-group pending-entries list is the structural fix for exactly that class of bug —
  `XAUTOCLAIM`/`XCLAIM` reclaim anything a dead consumer never acknowledged — but a sorted set
  is still the only structure here that can express "run at time T" and "slide that timer
  forward," which a stream cannot do without polling. **The two complement each other rather
  than one replacing the other**: the scheduler keeps owning *when*; streams own *what happened,
  what's in flight,* and *recovery*. The one concrete, lower-risk improvement worth making to
  `scheduler.py` itself, once the stream infrastructure exists: have `scheduler.run_once`'s
  dispatch publish onto a stream instead of calling the handler directly in-process, which
  shrinks the "orphaned forever" window from the whole handler down to one `XADD` and gives
  `idle_consolidate` (and any future job kind) the same reclaim and dead-lettering as everything
  else. That's a phase-2 item, not a blocker for this proposal.

## 3. The one hard constraint this design cannot violate

`_find_similar_tool_use()` (`agent.py:1908`) hybrid-searches `idx_tool_log` for prior similar
tool calls **mid-conversation, in the same multi-round tool loop** that may itself have just
written a new entry to that log a moment earlier. That's a genuine read-after-write dependency
within one request. Nothing in this proposal defers or batches that read: it has to see what the
current turn has already done. The dividing line this design draws, and holds to everywhere: **a
read that shapes this turn's answer stays synchronous and in-process, inside whichever worker is
handling that request; a write that only matters later goes on a stream.** Everything that
follows is downstream of that one sentence.

## 4. The gate's authority never moves

The write-confirmation gate (`redis_command_confirmation_message()`, `agent.py:720`, and
`sql_query_confirmation_message()`) exists because `POST /confirm_command` is a route the model
itself has no credentials to reach — a real human-in-the-loop boundary, not a flag the model can
flip. This proposal records the fact of a block and the fact of a confirmation on a stream. It
never gives a stream, the choreographer, any worker, or the triage service a way to *execute* a
blocked action on its own say-so. Concretely: a stream entry that dispatches deferred work (the
`work` stream, §6) carries a `kind` drawn from a closed, hardcoded handler registry — never a
tool name, never raw args a handler could forward to `redis_command` or `sql_write`. A stream
entry is a fact, or at most a request to do one specific, pre-approved *kind* of thing — never a
capability to run arbitrary model-chosen actions. This is the one invariant in this whole design
that is non-negotiable, and it applies identically to the new dispatch layer in §7: a request
stream entry can only ever mean "run this prompt through `_invoke()` under this session and
role," the exact same call the door would have made directly — a worker is not a more privileged
caller than the door was.

## 5. Stream topology

Under the existing `INDEX_NAMESPACE` convention every key in this project already follows
(`settings.py`'s `INDEX_NAMESPACE = "dflyrissystemharness:"`):

| Stream | Owns | Who reads it |
|---|---|---|
| `…:choreo:flow` | **What happened**, internal to a flow already being processed. Append-only, completed facts. Many independent readers, each with its own cursor. | `cg_auditor`, `cg_ops` |
| `…:choreo:work` | **What must still happen**, off the request path (e.g. a future tone/purpose judge pass). Claimable intent, competing consumers, retry, backoff. | `cg_worker` |
| `…:session:<session_id>:requests` | **A request not yet answered**, owned by exactly the session it belongs to. Claimable intent, competing consumers — this is the new dispatch front door, replacing a direct call into `_invoke()`. | `cg_agent` (and `cg_auditor`, read-only) |
| `…:session:<session_id>:responses` | **An answer produced**, owned by the same session. Fact, not intent — many independent readers. | `cg_auditor`; delivery to the one waiting caller is a separate mechanism, §7.5 |
| `…:choreo:dead` | Entries from any of the above that exhausted their delivery budget. No consumer group — a human (or a future librarian view) inspects it with `XRANGE`. | — |

`flow`/`work` are split by owned invariant, not execution order, as before. The two new
per-session streams extend that same principle one layer out: a *request* is intent (claimed
once, retried on failure, exactly like `work`); a *response* is a fact (fans out to however many
readers want it, exactly like `flow`). Session-owned rather than global, per the explicit
requirement this section implements: every door's call is tagged by the session it belongs to
from the moment it's accepted, so recovery, ordering, and audit all stay scoped to "this
session's story" rather than a global firehose a human has to filter by hand.

**Why per-session, and the scaling question that comes with it.** A dynamic, unbounded set of
stream keys (one pair per active session) means no single consumer can simply "subscribe to
everything" — Dragonfly Streams' consumer groups are bound to one stream key each. §7.3 covers
the mechanism (a small registry set plus multi-key `XREADGROUP`) that lets a fixed worker pool
track a changing set of session streams without enumerating or scanning the keyspace. At very
large concurrent-session counts, a flat per-session stream set stops being the right shape — see
§16's open question on sharding — but at the scale this harness runs at today (a single process,
a human-scale number of concurrent chat sessions), it's the simplest design that satisfies the
requirement as stated.

## 6. The choreographer: a thin contract, not an orchestrator

The choreographer itself makes no decisions about what a step, a request, or a response means.
It is: the publish-side helpers, the consumer-group bootstrap, a generic drain loop, and the
reclaim/dead-letter sweep — the same division of labor `scheduler.py` already uses between its
generic claim engine and the `kind`-specific handlers callers register.

```python
# choreo.py — public surface: Step, flow_scope(), FlowScope.record()/.under(),
# run_choreographer(), active_sessions(), and the dispatch helpers in §7.

async def run_choreographer(redis_client, consumers: dict[str, Consumer]) -> NoReturn:
    """Bootstrap every consumer group, then drain + reclaim each forever.
    Knows nothing about what any step, request, or response means -- that's
    each Consumer's job."""
    raise NotImplementedError

async def _drain_multi(redis_client, group: str, consumer: Consumer,
                        stream_keys: Callable[[], Awaitable[list[str]]]) -> NoReturn:
    """Like _drain, but the stream-key set is re-read every pass instead of
    fixed at startup -- the shape both the dispatch layer (one key per live
    session) and the fixed-stream consumers (flow/work, a one-element set)
    need. New sessions are picked up automatically; retired ones just stop
    appearing in the next pass."""
    me = f"{socket.gethostname()}:{os.getpid()}"
    while True:
        keys = await stream_keys()
        await _ensure_groups(redis_client, keys, group)        # XGROUP CREATE ... MKSTREAM, idempotent
        if not keys:
            await asyncio.sleep(consumer.idle_poll_s); continue
        batch = await redis_client.xreadgroup(group, me, {k: ">" for k in keys},
                                               count=CHOREO_BATCH, block=CHOREO_BLOCK_MS)
        for stream_key, entries in (batch or []):
            for entry_id, fields in entries:
                try:
                    await consumer.handle(stream_key, _decode(fields))   # not implemented here
                    await redis_client.xack(stream_key, group, entry_id)
                except Exception as e:
                    _log(f"{group}: entry on {stream_key} failed, leaving unacked: {e}")

async def _reclaim(redis_client, group: str, consumer: Consumer,
                    stream_keys: Callable[[], Awaitable[list[str]]]) -> NoReturn:
    """XAUTOCLAIM per stream key -- the orphan-sweep scheduler.py's docstring
    says it doesn't have. Past consumer.max_deliveries (read off XPENDING),
    dead-letter instead of retrying again."""
    raise NotImplementedError
```

Started once, alongside `scheduler.run_forever` at its existing call site (`app.py:4937`), on
the same event loop — this harness stays single-process; the choreographer, the agent worker
pool (§7.4), and the triage service (§7.7) are additional always-on tasks on that one loop, not
separate processes (though nothing about the design assumes single-process: consumer names are
`hostname:pid`-qualified from day one, so a future multi-process deployment needs no rename).

### Publishing, from inside `_run_tool_chat`

One call per step boundary, right where `_log_tool_use()` already runs today. `flow_id` now
arrives pre-minted from the dispatch layer (it *is* the request's `request_id`, §7.2) rather than
being generated fresh here — `_run_tool_chat` no longer mints its own:

```python
flow = choreo.flow_scope(flow_id=cfg["configurable"]["flow_id"], channel=channel,
                          actor=user_id, role=role, session_id=session_id)

await flow.record("turn.begin", prompt=prompt, tool_mode=tool_mode)
...
step_id = await flow.record("tool.call", tool=call["name"], args=call["args"],
                             outcome="ok" if error is None else "error", error=error or "",
                             shape=call_shape, prompt=prompt, reasoning=reasoning,
                             result=str(tool_msg.content), latency_ms=elapsed_ms)
...
await flow.record("turn.end", answer=answer, tokens=tokens, latency_ms=wall_ms)
```

A blocked write publishes `tool.blocked` at the exact point `_run_tool_chat` already decides to
block it — there is no execution, the block *is* the terminal state for that attempt:

```python
confirm_msg = redis_command_confirmation_message(call.get("args"))
if confirm_msg is not None:
    blocked_id = await flow.record("tool.blocked", tool="redis_command", args=call.get("args"),
                                    outcome="blocked", gate="write_confirmation")
    return confirm_msg_with_id(confirm_msg, blocked_id), total_tokens, tool_log_refs
```

`POST /confirm_command` needs exactly one new field to close the loop across its two separate
HTTP requests: the confirmation payload already carries `{"command"/"tool", "args"}`; it gains
`"blocked_step_id"`, echoed back from the message above. The confirming route then publishes the
resolution under the *same flow*:

```python
# app.py's confirm_command handler
flow = choreo.flow_scope(flow_id=await _flow_id_of(body["blocked_step_id"]), channel="api",
                          actor=auth_user, role=role, session_id=session_id).under(body["blocked_step_id"])
await flow.record("tool.confirmed", tool=tool, args=args, outcome="ok",
                   gate="write_confirmation", approved_by=auth_user)
result = await _call_tool_raw(tool, args, role=role, confirmed=True)
```

Role denials (`filter_tools_for_role`, `agent.py:293`) and dataset-scope denials
(`check_dataset_scope`) publish `policy.deny` the same way — today these refusals leave no trace
anywhere; afterwards, "what did users try to do that their role forbade?" is one query.

## 7. Request/response dispatch over per-session streams

This is the layer that answers the actual requirement: every call into the agent — from the
browser, the JSON API, the librarian dashboard, or an inbound MCP consult — is submitted to a
stream owned by its session, picked up by an agent subscribing to that stream as part of a
consumer group, and its response is tracked with the same durability, so a disruption or delay
anywhere in the chain — the caller, a tool, or the agent itself — is recoverable rather than lost.

### 7.1 Usage (caller's view)

A door's entire job shrinks to two calls — submit, then wait for the durable answer:

```python
# Any door: the Bottle chat route, the JSON API route, inbound_mcp.py's ask() handler.
# Still bridged into the one asyncio loop via run_coroutine_threadsafe exactly as today --
# only the body of the coroutine changes.
request_id = await choreo.submit_request(
    redis_client, session_id=session_id, channel="api", actor=user_id, role=role,
    prompt=user_input, variant=request_variant(user_id),   # "control" unless an experiment says otherwise
)
response = await choreo.wait_for_response(redis_client, session_id, request_id,
                                           timeout=REQUEST_TIMEOUT_S)
if response is None:
    raise TimeoutError(f"no response for {request_id} within {REQUEST_TIMEOUT_S}s -- "
                        "the request is still in the stream and still recoverable; "
                        "retrying wait_for_response with the same request_id is safe")
return response["answer"], response["activity"], response["cache_meta"]
```

The agent worker pool is a handful of tasks sharing the existing event loop, each running the
same loop shape as `_drain_multi` above, bound to one handler:

```python
async def handle_request(stream_key: str, req: dict) -> None:
    """The entire body of what used to be a direct call into _invoke(). Nothing
    about _invoke() itself changes -- it's still the same per-user_id cached
    compiled graph (app.py:_get_compiled), still the same checkpointer, still
    the same role/gate/dataset-scope logic inside it."""
    cfg_flow_id = req["request_id"]  # becomes flow_id for every inner choreo:flow step
    try:
        reply, activity, cache_meta = await _invoke(req["actor"], req["session_id"], req["prompt"],
                                                      flow_id=cfg_flow_id)
        await choreo.publish_response(redis_client, req, outcome="ok", answer=reply,
                                       activity=activity, cache_meta=cache_meta)
    except Exception as e:
        await choreo.publish_response(redis_client, req, outcome="error", error=str(e))
        raise  # left unacked on genuine infra failure; the triage service (§7.7) recovers it
```

And a librarian or analyst, later, comparing two agent variants over identical traffic (§7.6):

```sql
SELECT variant, COUNT(*) AS n, AVG(judge_voice) AS voice_score, AVG(latency_ms) AS avg_ms,
       SUM(outcome_ok) AS successes
FROM dflyrissystemharness:idx_audit
WHERE kind = 'dispatch.responded' AND ts > 1759449600
GROUP BY variant
ORDER BY avg_ms ASC
LIMIT 10
```

### 7.2 New streams and entry schemas

`…:session:<session_id>:requests` — one entry per inbound call, before any agent work starts:

```
v "1"
request_id      uuid    minted here, by the door, the instant the request is accepted --
                       becomes flow_id for every choreo:flow step this request goes on to produce
session_id, channel, actor, role
prompt, tool_mode
variant         string  which agent/prompt/config variant should handle this; "control" by default
submitted_at    epoch
```

`…:session:<session_id>:responses` — one entry per produced answer, correlated by `request_id`:

```
v "1"
request_id      uuid    joins back to the request entry, and to every choreo:flow step of that flow
session_id, variant
outcome         ok | error | timeout
answer, error
tokens, latency_ms
worker          string  hostname:pid of the agent worker that produced it -- for A/B + ops
produced_at     epoch
```

Both `dispatch.received` (written when a door accepts a request) and `dispatch.responded`
(written when a worker produces its answer) are folded into the **same** `idx_audit` index as
every other step (§9) rather than a third, separate schema — they carry `flow_id`, `channel`,
`actor`, `variant`, `prompt`/`answer`, and timestamps exactly like every other `kind` already
does, so one `WHERE flow_id = '...'` query returns the complete story: received → the inner
`turn.begin`/`tool.call`/.../`turn.end` steps from §6 → responded. The gap between `received` and
the inner `turn.begin` is queue wait time; the gap between `turn.end` and `responded` is delivery
time — both now independently visible, where today they're indistinguishable from "however long
the request took."

### 7.3 The active-sessions registry

A single Dragonfly SET, `…:choreo:active_sessions`, is the one piece of shared state that lets a
fixed worker pool, the auditor, and the triage service each discover the *current* set of
per-session stream keys without scanning the keyspace:

```python
async def submit_request(redis_client, *, session_id, **fields) -> str:
    request_id = str(uuid.uuid4())
    await redis_client.sadd(ACTIVE_SESSIONS_KEY, session_id)   # idempotent; a no-op after the first request
    await redis_client.xadd(request_stream_key(session_id), {"request_id": request_id, **fields})
    return request_id
```

A session is removed from the registry exactly where this codebase already decides a session is
over: the explicit `/chat/<session_id>/end` route, and the existing `idle_consolidate` scheduler
job (`new-capabilities.md` §3) on its 30-minutes-idle trigger — both already run at exactly the
right moment and both already have a handle on `session_id`, so each gains one `SREM` call. Once
removed, the next `_drain_multi`/`_reclaim` pass simply stops including that session's streams;
the streams themselves can be trimmed or left to expire on the same schedule as session
checkpoints already do.

### 7.4 The agent worker pool

A worker is the generic `_drain_multi` loop from §6, parameterized with `handle_request` from
§7.1 and `stream_keys = lambda: [request_stream_key(s) for s in await redis_client.smembers(ACTIVE_SESSIONS_KEY)]`,
in consumer group `cg_agent`. Nothing about `_get_compiled`/`_invoke` changes — a worker calls
exactly the function every door calls today, just triggered by a dequeued stream entry instead of
a direct call. This is deliberately the smallest possible change to the actual agent logic: the
entire value of this layer is in *what calls `_invoke()` and how its result gets back*, not in
`_invoke()` itself.

Because `XREADGROUP` on a stream hands out non-overlapping entries to the consumers in one group,
running more than one worker task (or, later, more than one process) is simply adding another
consumer name to `cg_agent` — ordinary competing-consumer scaling, no new mechanism needed. The
one ordering caveat: two messages submitted to the *same* session's stream in quick succession
could, in principle, be claimed by two different workers and processed out of order. In practice
a caller already waits for one response before sending the next turn in the same session (the
existing synchronous UX), so true intra-session concurrency is rare — but it is not structurally
impossible (a double-submitted form, two browser tabs on one session), and is named as an open
question in §16 rather than silently assumed away.

### 7.5 Response delivery: a durable fact, plus a lightweight wake-up

The response stream entry (§7.2) is the system of record — durable, indexed, replayable. But the
door that's actually waiting needs to *wake up* promptly, not poll. `publish_response` writes to
both, from one place, so there is exactly one writer and no risk of the two drifting apart:

```python
async def publish_response(redis_client, req: dict, **fields) -> None:
    doc = {"request_id": req["request_id"], "session_id": req["session_id"],
           "variant": req["variant"], "produced_at": time.time(), **fields}
    await redis_client.xadd(response_stream_key(req["session_id"]), doc)         # durable record
    wait_key = response_wait_key(req["session_id"], req["request_id"])
    await redis_client.rpush(wait_key, json.dumps(doc))                         # wake the waiter
    await redis_client.expire(wait_key, REQUEST_TIMEOUT_S)                      # ephemeral scaffolding only

async def wait_for_response(redis_client, session_id, request_id, timeout) -> Optional[dict]:
    wait_key = response_wait_key(session_id, request_id)
    popped = await redis_client.blpop(wait_key, timeout=timeout)
    return json.loads(popped[1]) if popped else None
```

`BLPOP` is a blocking read on a plain Dragonfly list, not a new primitive — the same kind of
request/reply-over-Redis pattern used everywhere this store is used for synchronous handoffs. The
list key is pure delivery scaffolding (it auto-expires) and carries no information the stream
entry doesn't already carry durably; it exists only so the one waiting caller doesn't have to
poll. If the worker that would have written it crashes first, nothing is lost: the request stays
unacknowledged in `cg_agent`'s pending-entries list, the triage service (§7.7) reclaims and
re-dispatches it, and `publish_response` eventually runs — the original caller's own `BLPOP` is
still blocking (up to `REQUEST_TIMEOUT_S`) and receives the answer exactly as if the first worker
had succeeded. If the caller's own process is gone by the time recovery finishes, the answer
still exists, durably, in the responses stream — retrievable by anyone who still has the
`request_id`, which is a meaningfully better failure mode than today's "the whole thing just
disappeared."

### 7.6 A/B testing: a column, not a parallel system

Every request already carries a `variant` field (§7.2), assigned however the caller decides —
a per-account rollout, a random split, a sticky per-session assignment — which this proposal
deliberately leaves out of scope (it's a product decision, not an infrastructure one). What this
layer guarantees is that **whatever `variant` a request carries rides all the way through**:
onto the request fact, onto every inner `choreo:flow` step via the shared `flow_id`, and onto the
response fact — so a later `GROUP BY variant` (§7.1's example query) compares two agent
configurations against genuinely disjoint, fairly-split live traffic, not a synthetic replay.
Shadow-mirroring (deliberately processing the *same* request twice, under two variants, purely to
compare answers without committing to either) is a natural extension of this same schema — a
second `submit_request` call with the same `prompt`/`session_id` but a different `variant` and a
*new* `request_id` linked via a `mirror_of` field — but is named as v2 scope in §16: it doubles
inference cost per request and raises the question of which variant's answer the real caller
ever sees, which this proposal doesn't need to answer to deliver split-traffic A/B comparison.

### 7.7 The triage service: recovering what the request/response layer can lose

A distinct task from an ordinary `cg_agent` worker — it never processes a fresh request itself.
Its job is exactly the two recovery cases this layer introduces:

```python
async def run_triage(redis_client, group="cg_agent") -> NoReturn:
    while True:
        for session_id in await redis_client.smembers(ACTIVE_SESSIONS_KEY):
            req_stream = request_stream_key(session_id)
            claimed = await redis_client.xautoclaim(req_stream, group, "triage",
                                                      min_idle_time=TRIAGE_MIN_IDLE_MS, start="0-0")
            for entry_id, fields in claimed[1]:
                if await _delivery_count(redis_client, req_stream, group, entry_id) > MAX_DELIVERIES:
                    await _dead_letter(redis_client, req_stream, group, entry_id, fields)
                else:
                    await handle_request(req_stream, _decode(fields))  # re-run it, same as any worker would
                    await redis_client.xack(req_stream, group, entry_id)
            await _flag_undelivered_responses(redis_client, session_id)   # not implemented here
        await asyncio.sleep(TRIAGE_INTERVAL_S)
```

Stuck requests (a worker claimed one and then died before acking it) are reclaimed via
`XAUTOCLAIM` and re-run — the same structural fix §2 already established for `scheduler.py`'s
orphan-job gap, applied here to live, in-flight requests instead of scheduled jobs.

The second case is new to this layer specifically: a **response that was produced but never
delivered** — the worker finished and called `publish_response`, but the waiting caller's
`BLPOP` had already timed out (or the caller's process itself died while waiting). This is not a
processing failure — the answer exists and is correct — so it is not retried or re-run. It is
flagged as its own fact (`dispatch.undelivered`, folded into `idx_audit` alongside everything
else), which is genuinely new observability: today, if a client gives up waiting mid-request,
there is no record anywhere that an answer was ever computed for it.

### 7.8 What becomes recoverable that wasn't

| Disruption | Today | With this layer |
|---|---|---|
| The agent process dies mid-tool-call | The request vanishes; the caller's HTTP connection errors out with no trace of what was attempted | The request stays in `cg_agent`'s PEL; triage reclaims and re-runs it; if the caller is still waiting, it gets the answer with no retry on its end |
| A tool call itself hangs or times out | The whole turn hangs until the caller's own timeout fires | Unchanged *inside* one worker's call (that's `_invoke()`'s own concern, out of scope here) — but the request is never lost even if the worker handling it is killed to break the hang |
| The caller's own connection drops before a reply | The in-flight answer, if one was ever produced, is discarded with the dead connection | The answer still lands durably in the responses stream; a retry with the same `request_id` (or a librarian query) can recover it |
| A burst of concurrent requests outpaces the agent | Requests queue up inside the one asyncio loop with no visibility into how backed up it is | Pending-entries-list depth per session is a direct, queryable signal (`XPENDING`), not something inferred from response-time degradation |

## 8. What moves out of the request path, what stays

**Moves to the dispatch layer (§7) and the `cg_auditor` consumer:** the entire call from a door
into `_invoke()` — previously a direct function call, now a stream round-trip — plus, as before,
both HFTextVectorizer embeddings per tool call (the single largest inline cost in
`_log_tool_use`), the `toollog:` hash write, `_ensure_tool_log_index`, its TTL, and
`_record_decision`'s `FT.SEARCH`-plus-`HINCRBY` ledger maintenance.

**Stays exactly where it is:** `_invoke()`'s own body, including the per-`user_id` compiled-graph
cache, the checkpointer, tool execution itself, the confirmation gate's decision point,
`filter_tools_for_role`, `check_dataset_scope`; and — because of §3 — `_find_similar_tool_use`
and the SQL-hint correlation it feeds. Those are reads that shape *this* turn's answer, not
writes or dispatch decisions that can be deferred.

`_log_tool_use()`'s body becomes a single `flow.record(...)` call, keeping the same
`Optional[str]` return contract `tool_log_refs` and the UI's "view raw" links already depend on.
`idx_tool_log` is superseded, not run in parallel with the new audit corpus: keeping both would
duplicate one record's shape across two schemas, so any future change to what gets logged would
need two coordinated edits. A one-off backfill script replays every existing `toollog:*` hash
onto the stream — the same path live traffic uses, which is the strongest argument that the
stream is the real source of truth going forward.

## 9. The auditor's record and its indexes

One JSON document per step — including the new `dispatch.received`/`dispatch.responded`/
`dispatch.undelivered` kinds from §7 — at `…:audit:<step_id>`, keyed by `step_id` alone (not
`<flow_id>:<step_id>`), so a `tool.confirmed` arriving in a *different HTTP request, hours later*
can still resolve the `tool.blocked` document it answers:

```json
{
  "schema": 1, "flow_id": "...", "step_id": "...", "parent_step_id": "", "resolved": 0,
  "kind": "tool.call", "channel": "api", "actor": "owen", "role": "librarian",
  "session_id": "...", "variant": "control", "ts": 1759500000.12, "latency_ms": 812,
  "tool": "sql_query", "shape": "SELECT ? FROM ? WHERE ?", "shape_key": "<sha1>",
  "outcome": "ok", "outcome_ok": 1, "error": "",
  "gate": "none", "policy_tags": [],
  "prompt": "...", "reasoning": "...", "answer": "...", "result_excerpt": "...",
  "verdicts": {
    "rule":  {"grounded": 1, "voice": 1, "in_scope": 1, "flags": [], "at": 1759500000.4},
    "judge": {"grounded": 0, "voice_score": 0.41, "purpose": "off_domain", "at": 0}
  },
  "reuse": {"decision_status": "confirmed", "prior_success_count": 3},
  "prompt_vector": [0.013, ...], "answer_vector": [0.004, ...]
}
```

A few load-bearing choices:

- **Booleans are NUMERIC, not TAG** (`outcome_ok`, `resolved`, `policy_violated`-style flags).
  `FT.AGGREGATE` can `AVG`/`SUM` a NUMERIC field but not a TAG, and the SQL translator used
  elsewhere in this project (`mcp/src/dfly_mcp/tools/sql.py`) raises on `IS NULL` against a TAG
  field — so "which gated actions were never confirmed" is `WHERE resolved = 0`, a plain NUMERIC
  comparison, not a null check the translator can't express.
- **`verdicts.rule` and `verdicts.judge` are disjoint JSONPaths, written by two different
  processes.** The auditor owns `$.verdicts.rule` — a cheap, deterministic pass evaluated
  straight from the three files already shipped under `knowledge/builtin/` (`policy/
  no_fabrication.md` → `grounded`, `tone/house_voice.md` → `voice`, `glossary/datasets.md` →
  `in_scope`), so the field names carry their own provenance and a librarian changes the rule by
  editing the knowledge doc, not this code. A future, slower LLM-judge pass (dispatched via the
  `work` stream, §5) owns `$.verdicts.judge` independently. Because the two paths never overlap,
  both writers issue plain `JSON.SET`s with no read-modify-write race to reason about — the
  shared-state question ("what happens if two things write this?") is answered by construction,
  not by a lock.
- **`channel`, `kind`, `gate`, `outcome`, `variant` are closed, low-cardinality enums, on
  purpose** — see the next point.

```
FT.CREATE dflyrissystemharness:idx_audit ON JSON PREFIX 1 dflyrissystemharness:audit: SCHEMA
  $.flow_id                     AS flow_id         TAG
  $.step_id                     AS step_id         TAG
  $.parent_step_id              AS parent_step_id  TAG
  $.resolved                    AS resolved        NUMERIC
  $.kind                        AS kind            TAG
  $.channel                     AS channel         TAG
  $.variant                     AS variant         TAG
  $.actor                       AS actor           TAG
  $.role                        AS role            TAG
  $.session_id                  AS session_id      TAG
  $.ts                          AS ts              NUMERIC SORTABLE
  $.latency_ms                  AS latency_ms      NUMERIC SORTABLE
  $.tool                        AS tool            TAG
  $.shape                       AS shape           TEXT
  $.shape_key                   AS shape_key       TAG
  $.outcome                     AS outcome         TAG
  $.outcome_ok                  AS outcome_ok      NUMERIC
  $.gate                        AS gate            TAG
  $.policy_tags[*]              AS policy          TAG
  $.prompt                      AS prompt          TEXT
  $.answer                      AS answer          TEXT
  $.verdicts.rule.grounded      AS grounded        NUMERIC
  $.verdicts.rule.voice         AS voice           NUMERIC
  $.verdicts.rule.in_scope      AS in_scope        NUMERIC
  $.verdicts.judge.voice_score  AS judge_voice     NUMERIC
  $.reuse.decision_status       AS decision_status TAG
  $.reuse.prior_success_count   AS prior_success_count NUMERIC SORTABLE
  $.prompt_vector               AS prompt_vec      VECTOR FLAT 6 TYPE FLOAT32 DIM 768 DISTANCE_METRIC COSINE
  $.answer_vector                AS answer_vec      VECTOR FLAT 6 TYPE FLOAT32 DIM 768 DISTANCE_METRIC COSINE
```

(`DIM 768` matches `settings.EMBEDDING_DIMS`; any connection touching this index must pin
`protocol=2`, per the RESP3/`FT.SEARCH` incompatibility `dragonfly-skills.md` already documents.)

**A second, separate index is a deliberate, verified necessity, not an afterthought.** The
obvious reuse query — "which `(tool, shape)` combos succeed reliably, grouped by shape" — would
run `GROUP BY shape_key` against `idx_audit`. `sql_query`'s own translator
(`mcp/src/dfly_mcp/tools/sql.py`, `HIGH_CARDINALITY_THRESHOLD = 1000`) rejects any `GROUP BY`
whose column would produce more than 1000 groups, specifically because that's "closer to a row
dump than an aggregate" — and `shape_key` is exactly that kind of high-cardinality column. So the
pre-aggregated decision ledger stays its own small HASH-backed index, already indexed and already
low-cardinality by construction, now derived rather than incremented (see §11):

```
FT.CREATE dflyrissystemharness:idx_decision ON HASH PREFIX 1 dflyrissystemharness:decision: SCHEMA
  tool TAG  shape TEXT  shape_key TAG  status TAG
  confirmations NUMERIC SORTABLE  corrections NUMERIC SORTABLE
  first_confirmed_at NUMERIC  last_confirmed_at NUMERIC SORTABLE  last_corrected_at NUMERIC
```

**Retention is derived from a document's own content, not tracked separately**: a step document
expires at a configured TTL *unless* it carries evidence — `gate != "none"`, any policy flags, or
a nonzero `reuse.prior_success_count` — generalizing the one retention rule this codebase already
has (a librarian-curated tool-log entry never expires) instead of adding a second, competing one.

## 10. A pre-existing gap this proposal makes urgent to close

Verified directly against the code while writing this proposal, not merely asserted: `sql_query`
(`mcp/src/dfly_mcp/tools/sql.py`) takes no role argument and applies no table-level access
control. `_show_tables()` filters anything under `INDEX_NAMESPACE` out of a `SHOW TABLES` *listing*
— but that's discoverability, not enforcement. A regular chat user's bound tool list already only
ever includes `sql_query` (`filter_tools_for_role`, `agent.py:293`), and nothing downstream of
that stops a literal `SELECT prompt, answer FROM dflyrissystemharness:idx_audit WHERE actor =
'someone_else'` from running if the table name is known or guessed. This gap exists today
against `idx_tool_log`; it becomes substantially higher-stakes once `idx_audit` holds every
user's raw prompts, reasoning, *and full request/response pairs* across all five channels in one
place. **This should be fixed in `sql.py`'s existing guard layer (the same function that already
rejects `JOIN` and raw `VECTOR` selection) before this proposal ships**, not treated as a
nice-to-have: a non-librarian role should be refused on any namespaced index, full stop. It
closes the hole for every internal index at once, not just the new one.

## 11. Failure, retry, and backpressure, compared to what exists today

| Concern | `scheduler.py` today | This proposal |
|---|---|---|
| exactly-once claim | one Lua `EVAL`: `ZRANGEBYSCORE` + `ZREM` atomically | `XREADGROUP >` moves the entry into the group's PEL — the server does this |
| attempt count | an `attempts` field, `HINCRBY`'d by hand | the PEL's own delivery count — no counter to keep in sync |
| crash mid-work (a job, or now a live request) | **orphaned forever** (the documented, accepted gap) | `XAUTOCLAIM`/`XCLAIM` reclaim it — the structural fix for that exact gap, now applied to in-flight requests too (§7.7) |
| terminal failure | `status=failed`, removed from the due set | `XADD` onto `…:choreo:dead`, then `XACK` the original — inspectable, not silently dropped |
| a produced result nobody picked up | not a case that exists — a job has no "caller waiting for the answer" | `dispatch.undelivered` (§7.7) — flagged, not retried, since the answer is already correct |
| replay | not possible — the due-set entry is gone | reset a consumer group's cursor to `0` |

**Backpressure and trimming.** No flat `MAXLEN` trim — that would risk silently discarding
entries a lagging consumer group hasn't read yet, which is unacceptable for an audit log or a
request someone is still waiting on. Instead the trim watermark is computed per run: for each
consumer group, the oldest id still in its PEL (or its last-delivered id if the PEL is empty);
trim only up to the minimum of those across every group reading that stream. A consumer that
falls behind costs memory, never data. Only past a hard operational cap does the trimmer trim
anyway — and even then it publishes one `audit.gap` entry first, so that loss is itself a
recorded, queryable fact rather than a silent one. The governing rule: **this system may lose
data loudly; it must never lose data silently.**

**The ledger is recomputed, never incremented.** `_record_decision`'s `HINCRBY` discipline works
today because each tool call writes it exactly once, synchronously. At-least-once stream
delivery changes that guarantee — a re-delivered `tool.call` entry would double-increment a
counter. The auditor instead derives `confirmations`/`corrections` by recomputing them from
`idx_audit` on every delivery (an `FT.SEARCH` count, same query `_shape_success_count` already
runs today) and writes the result as an absolute `HSET`, not an increment — re-delivery converges
to the same number instead of drifting upward. `librarian_approved` status keeps its existing
"never downgraded" rule unchanged.

**A cheap, independent second consumer is worth adding on day one.** Alongside `cg_auditor`, a
`cg_ops` consumer group on the `flow` stream that does nothing but append one JSON line per step
to a local file — extending the exact convention `scheduler.py`'s own `SCHEDULER_JOB_LOG_FILE`
already establishes ("checkable even when the store is the thing under suspicion"). It's a
handful of lines, has its own failure domain, and means flow activity stays checkable even if the
auditor itself is wedged or the vectorizer is down.

## 12. The actual payoff: collapsing repeat decisions into deterministic replay

The system already does a narrow version of "reuse instead of re-deciding": `_find_similar_tool_use`
surfaces a prior successful `(tool, args, shape)` combination as a hint, scoped to a single SQL
shape. Because every step in this design shares one `flow_id`, carries its own args, and is
ordered, the audit corpus can answer a bigger question than that: **was an entire flow —
every step of it, including its original request and final response — successful, ungated,
grounded, and composed only of deterministic reads?** A `turn.end` step whose preceding steps all
satisfy that gets `reuse.decision_status` (and a flow-level `reuse_eligible` flag) marking it as
a **replayable plan**, not just a cached answer string. That's a materially different, and
better, capability than the existing semantic cache: the cache returns yesterday's *answer* for a
near-duplicate prompt; a replayed plan re-runs yesterday's *tool calls* against *today's* live
data, with zero LLM rounds, whenever a new prompt matches one closely enough. Combined with the
A/B `variant` tagging in §7.6, this generalizes further still: a flow that replays reliably under
the *current* variant and is strictly faster or safer than the *alternative* variant's equivalent
flow is itself evidence for which variant should become the default.

## 13. Queries this unlocks

*"Which tool-call shapes are safe to answer deterministically next time, with no LLM call?"* —
against the pre-aggregated ledger, not `idx_audit` directly, for the cardinality reason in §9:

```sql
SELECT tool, shape, status, confirmations, corrections
FROM dflyrissystemharness:idx_decision
WHERE corrections = 0 AND confirmations >= 3
ORDER BY confirmations DESC
LIMIT 50
```

*"Did any flow in the last 24 hours violate the no-fabrication policy?"* — `sql_query` has no
date/time layer, so time filters are a plain epoch comparison on the NUMERIC `ts` field:

```sql
SELECT flow_id, channel, actor, ts, answer
FROM dflyrissystemharness:idx_audit
WHERE kind = 'turn.end' AND grounded = 0 AND ts > 1759449600
ORDER BY ts DESC
LIMIT 50
```

*"Which gated write attempts were blocked and never confirmed by a human?"*

```sql
SELECT flow_id, actor, channel, tool, ts
FROM dflyrissystemharness:idx_audit
WHERE kind = 'tool.blocked' AND resolved = 0 AND ts > 1759449600
ORDER BY ts DESC
LIMIT 100
```

*"Which responses were computed but never delivered to anyone — and how often does that happen,
per channel?"* — new, because §7.7 now records this case explicitly instead of it being invisible:

```sql
SELECT channel, COUNT(*) AS undelivered
FROM dflyrissystemharness:idx_audit
WHERE kind = 'dispatch.undelivered' AND ts > 1759449600
GROUP BY channel
ORDER BY undelivered DESC
```

*A/B comparison — two variants over the same traffic shape (also §7.1):*

```sql
SELECT variant, COUNT(*) AS n, AVG(judge_voice) AS voice_score, AVG(latency_ms) AS avg_ms
FROM dflyrissystemharness:idx_audit
WHERE kind = 'dispatch.responded' AND ts > 1759449600
GROUP BY variant
ORDER BY avg_ms ASC
```

*Reuse lookup — the generalized successor to `_find_similar_tool_use`, now scoped to whole
flows instead of one SQL shape:*

```python
hits = await hybrid_search(
    redis_client, "dflyrissystemharness:idx_audit",
    text=prompt, vector_field="prompt_vec", vector=_embed(vectorizer, prompt),
    fusion=RRF(constant=60),
    load_fields=["flow_id", "step_id", "tool", "shape", "outcome", "decision_status",
                 "prior_success_count", "actor", "channel", "variant"],
    limit=20,
)
# FT.HYBRID's FILTER doesn't restrict candidates on this Dragonfly build (see hybrid.py) --
# restriction happens client-side, exactly as _find_similar_tool_use already does today.
reusable = hybrid_keep(hits, where=lambda f: f["outcome"] == "ok" and f["decision_status"] in
                        ("confirmed", "librarian_approved"))
```

## 14. Tradeoffs accepted

- We accept a request/response round-trip through Dragonfly (an `XADD`, a worker dequeue, a
  `BLPOP`) in place of a direct function call, in exchange for a request and its answer both
  surviving a crash of the process that was handling them.
- We accept eventual consistency for "view raw" links (a brief window where a step's audit
  document doesn't exist yet) in exchange for removing two synchronous embeddings and an
  `FT.SEARCH` from every tool call's latency.
- We accept that a hard process crash between a step and `turn.end` loses that one step, in
  exchange for one entry per completed step instead of a start/end pair for every step — the
  `turn.begin`/`turn.end` bracket turns the gap into a query, not an invisible hole.
- We accept a real migration (backfilling 30 days of `toollog:*` hashes onto the stream, then
  retiring `idx_tool_log`) in exchange for one audit corpus instead of two overlapping schemas
  that would otherwise need coordinated edits forever.
- We accept recomputing the decision ledger per delivery (an `FT.SEARCH` count) instead of a
  cheap increment, in exchange for correctness under at-least-once delivery and after a full
  replay.
- We accept one more always-on task (now several: the choreographer, the agent worker pool, the
  triage service) sharing this harness's single event loop, bounded by giving embedding-heavy
  work its own dedicated single-worker executor so it can never starve a live chat turn of the
  default one.
- We accept that per-session streams mean no single consumer can simply "subscribe to
  everything" — every consumer (workers, auditor, triage) re-reads the active-sessions registry
  on a cadence, in exchange for the explicit requirement that recovery and audit stay scoped by
  session rather than one unscoped global firehose.
- We accept that `variant` assignment itself (who decides a request is "control" vs. an
  experiment arm) is out of this proposal's scope, in exchange for keeping the infrastructure
  decision (can we compare two variants at all) separate from the product decision (how traffic
  gets split between them).

## 15. Alternatives considered

- **Per-channel streams** instead of one `flow` stream plus a `channel` field. Loses on interface
  depth: the auditor's entire job is "every step of every flow," so splitting by channel would
  force the one consumer that most wants the unified view to fan in N cursors itself, and a
  future shard count would leak the channel list into the transport layer.
- **An in-process `asyncio.Future`/`Event`, keyed by request_id, instead of a Dragonfly-backed
  `BLPOP`, for response delivery.** Simpler and lower-latency when nothing fails. Rejected because
  it fails exactly the case this layer exists for: if the agent-handling process (or the one
  holding the waiting coroutine) restarts, every in-flight `Future` is gone with it, regardless of
  whether the agent itself ever produced an answer. A store-backed wait survives either side
  restarting independently.
- **One global request stream with a `session_id` field, instead of one stream per session.**
  Matches Streams' natural competing-consumers model more simply (one `XREADGROUP`, no registry,
  no multi-key fan-in) and avoids the per-session registry's extra moving part. Rejected because
  it's not what was specified — "streams owned and identified by session" — and because
  recovery/observability scoped to "this session's pending work" (what the triage service and a
  librarian both actually want to inspect) is a filter on a registry-driven per-session view here,
  versus a `WHERE session_id = ...` scan of one shared PEL there. The fixed-shard-count path named
  in §5 and §16 is the fallback if per-session streams stop scaling before this tradeoff needs
  revisiting.
- **Keep the auditor synchronous and inline, just tidied up** (unrelated to the dispatch layer,
  carried over from the original proposal). Loses for three concrete reasons: it keeps the
  embedding cost on the user's latency budget forever; it makes a future LLM-based tone/purpose
  judge structurally impossible; and a bug in a verdict rule stays wrong forever, where a
  stream-fed auditor can be re-derived by resetting a cursor.
- **Fold the choreographer into `scheduler.py`.** Rejected because it conflates two different
  invariants under one module — "claimable" there means due-set membership (a point-in-time
  fact); here it means delivered-but-unacknowledged (a consumer-group fact).
- **Full shadow-mirroring (processing every request under every variant) as the default A/B
  mechanism**, instead of split assignment. Rejected for v1: it doubles inference cost per
  request and introduces an unresolved product question (which variant's answer does the real
  caller receive?) that split assignment never has to answer. Named as v2 scope in §7.6.

## 16. Open questions for a human to resolve

- At what concurrent-session count does a per-session stream pair, discovered via one registry
  set and a multi-key `XREADGROUP`, stop being the right shape — and if it does, is a fixed shard
  count (sessions hashed onto `session_shard:0`..`:N` streams) an acceptable fallback, given it
  reintroduces exactly the per-shard group topology §5 argues against doing per-channel?
- Two messages submitted to the same session in quick succession could be claimed by two
  different `cg_agent` workers and processed out of order (§7.4). Is that an acceptable, named
  risk at this harness's actual traffic pattern, or does it need a consistent-hashing assignment
  (same session always lands on the same worker) before this ships?
- What's the right `REQUEST_TIMEOUT_S` for `wait_for_response`'s `BLPOP`, relative to the
  existing `600` second timeout `run_coroutine_threadsafe(...).result(...)` already uses today —
  same value, or does decoupling dispatch from processing change what "too long" means for a
  caller?
- How does `inbound_mcp.py`'s stdio-based `ask()`/`ask_guided()` entry point fit this pattern
  specifically — does it submit through the same per-session streams as the browser/API doors,
  and if the external agent on the other end of stdio disconnects mid-wait, does its request still
  get processed and simply go unretrieved (consistent with §7.8's "caller's connection drops"
  row), or does it need its own cancellation signal?
- Is a `JSON.SET` immediately visible to the very next `FT.SEARCH` on this Dragonfly build, or
  could indexing lag make the recomputed decision-ledger count (§11) briefly stale by one entry?
- Does `ON JSON` here accept a `VECTOR` field backed by a JSON float array the same way the
  existing `ON HASH` vector fields work, on this Dragonfly version?
- Do `XAUTOCLAIM`/`XPENDING`'s reply shapes come back as redis-py's async client expects under
  the `protocol=2` pin this project already carries for the unrelated `FT.SEARCH`/RESP3 gotcha?
- Who decides `variant` assignment (§7.6/§14), and is split-by-percentage, split-by-account, or
  something else the right default once this ships?
- Should the `sql_query` namespace/role gap in §10 ship as part of this work, or as its own
  immediate, separate fix, given it's a pre-existing hole this proposal only makes more urgent?

## 17. Next implementation step

Build `choreo.py`'s `submit_request`/`wait_for_response`/`publish_response` (§7) first, ahead of
the step-level `Step`/`flow_scope()` machinery from §6 — wire exactly one door (the JSON API
route, the simplest of the five) to submit through a per-session stream and wait on the reply
list, with a single hardcoded `cg_agent` worker that calls `_invoke()` unchanged and no triage
service running yet. This proves the request/response round-trip and the recoverability it
buys end-to-end — including deliberately killing the worker mid-request and confirming the
caller still gets an answer once it restarts — before any audit schema, `FT.CREATE`, or A/B
reporting exists at all.
