# Why Dragonfly Is the Centerpiece of This Harness

## 1. The claim

Strip away the LangGraph wiring, the FastAPI routes, and the MCP plumbing, and this harness is
a thin layer of orchestration sitting on top of one load-bearing system: **DragonflyDB**. Every
feature that makes this agent feel fast, cheap to run, and trustworthy under concurrent load —
the semantic cache, the long-term memory, the dataset router, the tool-trust ledger, the
knowledge base, the cross-index joins — is the same data structure trick applied over and over:
*push the work Dragonfly is good at as close to the hot path as possible, and keep the slow,
expensive, or fragile systems (the LLM, external data sources, a human reviewer) as far from it
as the design allows.*

That's only a viable strategy if the store you're leaning on can absorb that traffic without
becoming the bottleneck itself. A conversational agent doesn't make one request per turn — it
makes a *burst*: a semantic-cache lookup, a session-checkpoint read, a long-term-memory vector
search, a dataset-topic cosine match, a tool-log hybrid search, one or more actual data queries,
then a checkpoint write and a cache write on the way out. Multiply that by every concurrent
session, every librarian running an ad-hoc query, every external agent calling in over MCP, and
you have a workload that looks less like "a database" and more like "the central nervous system
of a small distributed application." Dragonfly is the piece of this stack built to be exactly
that, and the rest of this document explains why, concretely, feature by feature.

## 2. The engine underneath: multi-threaded, shared-nothing, and why that matters here

Dragonfly is API-compatible with Redis, but it is not Redis internally, and the difference is
precisely the one that matters for an agent workload. Redis is single-threaded: one event loop,
one core doing real work, no matter how many CPUs the box has. Dragonfly instead shards the
keyspace across threads — each thread owns its own slice of the hash table and serves it
independently, with no global lock and no single core serializing every operation in the
process. I/O is handled through `io_uring` rather than blocking syscalls, and each thread runs
cooperative fibers instead of callbacks, so a thread can juggle thousands of in-flight requests
without the coordination overhead a classic thread-per-connection model would impose. The result
is a store that scales *up* with the box: give it more cores, and — because there's no
single-threaded ceiling — it uses them, for both throughput and tail latency.

Why does a chat agent care about this? Three reasons specific to this harness:

- **The request pattern is naturally parallel, not sequential.** A single turn touches the
  semantic cache, the checkpoint store, and the long-term memory store — three logically
  separate concerns that, in this harness, all happen to live in the same Dragonfly instance.
  Pipelining and Dragonfly's per-thread sharding mean these aren't fighting each other for a
  single core's attention; they land on whichever shard owns that key and execute in parallel
  with everything else in flight.
- **Latency budget is tiny and non-negotiable.** Every piece of pre-LLM work — the cache check,
  the memory recall, the dataset-scope gate — has to resolve in low single-digit milliseconds,
  because it's pure overhead sitting in front of a multi-second LLM call. If the data layer added
  real latency here, every one of these "free" optimizations would start costing user-perceived
  time instead of saving it. A shared-nothing, `io_uring`-backed engine keeps that overhead near
  zero even as concurrent sessions stack up.
- **Multi-tenancy is the normal case, not an edge case.** Five different kinds of client hit this
  same instance concurrently — browser chat users, the librarian dashboard, JSON API callers,
  an inbound MCP door for external agents, and the agent's own outbound MCP toolbox. None of them
  get a dedicated shard of capacity; they all compete for the same multi-threaded engine. The
  whole design only holds together if that contention is cheap, which is the specific promise of
  a shared-nothing architecture over a single-threaded one.

None of what follows — the caching, the vector search, the dynamic knowledge layer — is a novel
idea on its own. What makes it practical *here*, at the latency and concurrency this harness
actually produces, is that one engine underneath all of it is built to not fall over when every
one of these patterns is happening at once, for every active session, all the time.

## 3. Pattern: deduplication, to kill expensive work before it starts

The most direct way Dragonfly saves money in this harness is by never calling the LLM twice for
the same question. The **semantic cache** (`DragonflySemanticCache`, index `llm_semantic_cache`)
sits in front of every single turn: your message gets embedded, compared against prior
prompt/response pairs in that session via cosine distance, and if it's close enough (within the
configured threshold, default `0.15`), the cached response comes back immediately — no LLM
round-trip, no token spend, no wait.

This only works as a cost play if the dedup check itself is nearly free. If checking the cache
took as long as just calling the LLM, there'd be no point — you'd have added a step, not removed
one. Because the check is a vector KNN lookup against an in-memory, multi-threaded index, it
costs single-digit milliseconds, which is the entire reason it's worth doing on *every* turn
rather than selectively. Deduplication as a strategy is only as good as the deduplication check
is cheap, and that's a direct function of the store it runs against.

The same idea shows up one layer down, in the tool-trust ledger: before the agent decides how to
answer a data question, it hybrid-searches the tool-call log (`idx_tool_log`) for similar past
`(tool, args, shape)` combinations that have already worked. That's deduplication of *effort*,
not just of LLM calls — instead of re-deriving the right query shape from scratch every time, a
shape that's succeeded three times (or been librarian-confirmed once) gets surfaced as a trusted
hint. Again, this is only worth doing per-turn because the search itself is cheap enough to not
matter.

## 4. Pattern: cache-aside, to protect the systems that can't take the load

Classic cache-aside — check the cache, fall back to the system of record on a miss, populate the
cache for next time — shows up explicitly in this codebase's own guidance (see
`dragonfly-skills.md` §3), but the more interesting instance of it in this harness isn't a
literal key/value cache. It's architectural: **every expensive or fragile backend in this stack
sits behind a Dragonfly-backed layer that insulates it from direct, repeated hits.**

Two concrete examples:

- The rideshare dataset (`idx_takearide_*`, seven indexes) is fed by a CockroachDB
  change-data-capture stream. CRDB is a transactional system of record, not something you want a
  chat agent hammering with ad-hoc analytical queries on every user turn. In practice, the agent
  never touches CRDB at all — it queries the Dragonfly-side search indexes that the CDC feed
  keeps current. Dragonfly is the cache-aside layer standing between "agent asks a question" and
  "transactional database takes the hit."
- The LLM itself is the most expensive and rate-limited resource in the whole system, and the
  semantic cache (§3) is cache-aside applied to it directly: check Dragonfly first, only fall
  through to the model server on a genuine miss.

The pattern generalizes: anywhere this harness has something slow, rate-limited, or delicate
downstream — a transactional database, a model server, a human reviewer — it's Dragonfly sitting
in front of it, absorbing the repeated-read traffic so the fragile thing underneath only sees
the traffic that actually needs it.

## 5. Pattern: vector and hybrid search, as the substrate for memory and routing

This is the pattern that shows up the most times, in the most different places, because
"semantic recall" is the common primitive behind nearly every piece of agent-side intelligence in
this harness:

- **Semantic cache** (§3) — cosine similarity over prompt embeddings.
- **Long-term memory** — the `retrieve_memories` node embeds your latest message and runs a
  semantic search against `DragonflyRedisStore`'s long-term namespace, pulling the top 3 relevant
  facts/preferences from past sessions into the system prompt before the model ever sees your
  question.
- **Dataset-scope routing** — `check_dataset_scope()` cosine-matches each incoming message
  against every dataset's topic vector (index name, fields, librarian description) so an
  off-topic question never gets routed to the wrong dataset's tools.
- **Tool-use trust** — `_find_similar_tool_use()` runs a *hybrid* search (RRF fusion, not pure
  KNN) over the tool-call log, combining keyword and vector signal so the right past example
  surfaces even when the new question doesn't phrase things identically.
- **Knowledge-base facts** — reference material (the dataset glossary, for example) is
  hybrid-searched per turn against the grounding knowledge store and only attached to the prompt
  when the match clears a minimum score — irrelevant facts never get a chance to pollute context.
- **The outbound toolbox itself** exposes `vector_search` and `hybrid_search` directly, so any
  client — the agent, a librarian, an external MCP caller — can run "find things like this" or
  blended keyword+semantic queries without hand-rolling the math.
- **The choreo auditor** (§8) embeds both the prompt and the reply of every dispatched call
  (`prompt_vec`/`reply_vec` on `idx_audit`), so "find past calls like this one" works over what
  was asked *and* over what the agent actually said back.

The reason this is worth calling out as *one* pattern rather than five unrelated features: it's
only affordable because Dragonfly's native search module means vector and hybrid search live in
the same engine as everything else, not in a bolted-on vector database with its own replication,
its own latency profile, and its own operational surface. A TAG filter, a NUMERIC range, a
full-text match, and a vector KNN query can all be combined in a single `FT.SEARCH` /
`FT.AGGREGATE` call against the same index. That's what makes it reasonable to run semantic
search on *every turn, in multiple places*, rather than treating it as an expensive operation
reserved for a dedicated "search this corpus" feature.

## 6. Pattern: exposing fast retrieval directly as tools

The outbound MCP toolbox (`mcp/src/dfly_mcp/`) is the clearest statement of what this harness
bets on: give the agent (and any other MCP client) a set of tools that are *fast enough to call
interactively, mid-conversation*, instead of tools that require a batch job or an ETL hop.
`ft_search`, `ft_aggregate`, `numeric_aggregate`, `tag_values`, `build_filter_query` (compiling a
`{field: value}` dict into correctly-typed RediSearch syntax without the model having to
hand-write it), `topk_*` probabilistic counting, and `sql_query`/`sql_write` (SQL translated to
RediSearch under the hood, writes gated) are all structured-query primitives that return in
milliseconds against a live, multi-threaded index.

The cross-index join tools (`find_join_candidates`, `build_join_index`, `query_via_join`) are
the sharpest example of what this buys you: Dragonfly has no native JOIN, so instead of punting
that to a separate analytical engine, the toolbox builds a bridge index *on demand* and queries
through it. That's only a reasonable design if building a throwaway index is cheap and fast
enough to do inline with a conversation — which it is, precisely because index construction and
lookup both run through the same multi-threaded engine as everything else. A slower store would
force that join into an offline batch step; here it's just another tool call.

## 7. Pattern: dynamic, updatable knowledge that shapes how the agent behaves

The grounding knowledge base is where Dragonfly stops being "the data layer" and starts being
"the thing that defines the agent's personality, limits, and domain fluency" — and it updates
without a redeploy. It splits into two kinds of content, stored and retrieved differently on
purpose:

- **Rules** (`kind: rule`) — tone, hard policy, actionable limits. House voice
  (`tone/house_voice.md`: attribute every number to the tool that produced it) and the
  no-fabrication policy (`policy/no_fabrication.md`: every stat in tool mode must come from
  *this turn's* tool result) are baked into a static block that's identical on every single
  turn. That's a deliberate trade: because the block never changes, it never busts the model
  server's prompt cache — Dragonfly is being used here to keep something *stable*, not to make
  it dynamic, which is just as important a use of a fast store as the retrieval cases above.
- **Facts** (`kind: fact`) — domain knowledge that's only relevant sometimes (what's actually in
  the zoo-revenue dataset, say). These are hybrid-searched fresh on every turn and attached only
  on a strong match, exactly like the knowledge-base retrieval described in §5.

A librarian can add either kind through a UI form — no script, no redeploy, no waiting for a
release — and it's live on the next turn. The decision ledger (§3) is the operational mirror of
this: it's "knowledge" too, just about which query shapes the agent should trust, updated the
same way — organically through repeated success, or instantly through librarian confirmation.
Both systems exist because writing to and re-reading from Dragonfly is cheap enough that "check
for updated guidance on every turn" is a viable design, not an optimization you'd have to
special-case or batch.

## 8. Pattern: Streams, as the substrate for recoverable dispatch and a searchable audit trail

Every pattern so far is about making a *read* cheap enough to run on every turn. This one applies
the same argument to the request itself. Until recently, a call from any door — the browser, the
JSON API, an inbound MCP consult — went straight into the agent as a direct function call on
whichever coroutine happened to be handling that request. If that coroutine died mid-flight — a
worker crash, a wedged tool call — the request simply vanished: no record it was ever received,
nothing to recover, nothing to retry.

`choreo.py` replaces that direct call with a Dragonfly **Stream** owned by the request's session:
the door submits (`choreo.submit_request`), a pool of `cg_agent` workers reads it as members of a
consumer group and runs the same agent logic unchanged, and the caller blocks on a reply list fed
from a durable response stream (`choreo.wait_for_response`/`publish_response`) instead of waiting
on that one coroutine's survival. This is only affordable because of the same property §2 and §3
already established: `XADD`/`XREADGROUP` against a shared-nothing engine is cheap enough to put on
the hot path of *every single request*, not just a cache lookup. A slower store would make
"durable message queue in front of every call" a special-case architecture decision reserved for
requests that seem to need it; here it's just how a request arrives, every time, by default.

The specific thing Streams buy that a cache or a plain key never could: **recoverability through
a consumer group's pending-entries list.** If a worker dies holding a claimed request, it stays
visible in the group's PEL — inspectable via `XPENDING`, reclaimable via `XCLAIM`/`XAUTOCLAIM` —
instead of disappearing with the process that held it. `scheduler.py`, this harness's older
due-job engine, documents the identical gap for its own sorted-set claim script and accepts it
outright: "a job whose process dies while it is `status=running` is orphaned... there is no sweep
today." Streams' consumer-group semantics are the structural fix for that exact class of bug,
proven out here for live request dispatch first.

Durable storage alone isn't search, though, and that's where the **auditor** (`auditor.py`)
completes the pattern. It reads both the request and response streams under its *own* consumer
group, `cg_auditor` — a second independent reader of the same facts, not competition for the
`cg_agent` workers that have to act on them, the same "many readers, one cursor each" shape §7's
knowledge base already uses — and folds every dispatched call into one JSON document, indexed as
`idx_audit` with both a `prompt_vec` and a `reply_vec` field. That's the first `ON JSON` index in
this codebase to carry a `VECTOR` field at all (every other one, including `idx_tool_log`, is
`ON HASH`), and it works for the same underlying reason everything else in §5 does: vector search
is native to the engine, so adding a sixth hybrid-searchable surface costs nothing architecturally
beyond the schema itself. The payoff is direct: what used to be durably stored but invisible —
which calls were slow, which errored, which hit a `sql_wizard` interrupt — is now one `sql_query`
or `hybrid_search` call away, joined by the same `request_id` the dispatch layer already mints.

## 9. One backing store, every kind of client, the same behavior

Five different surfaces reach this agent: browser chat, the librarian dashboard, a JSON API for
programmatic callers, an inbound MCP door that lets an external agent (Claude Code, Claude
Desktop) consult this harness the way a human uses the chat UI, and the outbound MCP toolbox that
exposes Dragonfly operations directly to any MCP client. They differ in auth, in role (a regular
chat user is restricted to read-only `sql_query`; a librarian gets the full toolbox including the
gated `redis_command` escape hatch), and in protocol. They do **not** differ in which semantic
cache they hit, which long-term memories they can recall, which knowledge-base rules apply, or
which tool-trust hints they get surfaced — because all of it lives in the one Dragonfly instance
underneath, regardless of which door the request came through.

That consistency is a direct payoff of the architecture, not a feature anyone had to build
separately per surface. An external agent calling in over `inbound_mcp.py` gets the same
grounded, memory-aware behavior a browser user gets, because it's running the same agent against
the same store. If each client type had its own cache or its own memory layer, keeping tone,
limits, and learned trust in sync across all of them would be its own ongoing integration
project. Here it's just: one store, one source of truth, read and written from five directions.

## 10. Why this adds up to "the right partner technology," not just "a fast database"

A conventional version of this stack would need, at minimum: a cache layer, a vector database,
a session store, a search/analytics engine, a job queue, and a pub/sub or message-streaming bus —
each a separate system, each with its own latency characteristics, its own failure modes, and its
own ops burden. Dragonfly collapses all of it into one multi-threaded, shared-nothing process that
happens to speak the Redis protocol everyone already has a client for. The guidance in this repo
is explicit about the scaling implication: a single Dragonfly node can often replace what would
otherwise be a multi-node Redis Cluster, and tiered SSD storage extends effective capacity 2–5x
beyond RAM without giving up sub-millisecond latency on the active working set — which matters for
a harness whose memory, knowledge, and audit stores are meant to grow for as long as people keep
using it.

That's the actual case for affordability: not that Dragonfly is cheap per operation (though the
shared-nothing design does mean you scale by adding cores to one box well past the point a
single-threaded store would plateau), but that it is cheap in the number of *systems* you need to
run, operate, monitor, and keep consistent with each other. Every pattern in this document —
dedup, cache-aside, vector/hybrid search, fast exposed retrieval, dynamic knowledge, recoverable
stream dispatch — is a pattern this harness gets to use *liberally, on every turn, without a
latency tax*, because the ranking, counting, sorting, caching, querying, and now messaging all
happen inside one engine built from the ground up to do all six of those things at once, under
real concurrent load, without the single-threaded ceiling that would otherwise force you to pick
which ones you can afford to run on every message and which ones have to be batched, cached
separately, or skipped.

That's the actual thesis: Dragonfly isn't a component of this harness. It's the substrate the
rest of the harness's intelligence is built on top of — and it can be, specifically, because of
the multi-threaded, shared-nothing engine described in Section 2.
