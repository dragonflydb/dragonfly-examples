# How Memory Works in This Agent

This agent runs three layers of memory, each doing its own job. Here's how they play together from inside a running conversation.

---

## Layer 1 — Semantic Cache (session-specific, prompt-level deduplication)

Before the LLM ever gets called, every message you send gets checked against a **semantic cache** stored in DragonflyDB (`DragonflySemanticCache`). The cache holds prior prompt/response pairs as vector embeddings. If your new message is close enough to a cached prompt (within the `--threshold` cosine distance, default `0.15`), the cached response comes back immediately. No LLM call, no wait.

This isn't "memory" in the conversational sense. It's a cost and latency play. The cache is local to one session for one user: two different users asking the same question never share a cache hit, and the same user in two different sessions asking the same question won't get one either.

**What it stores:** the prompt text and the LLM's response, indexed as a 768-dimension vector (`sentence-transformers/all-mpnet-base-v2`).

**Where it lives:** DragonflyDB, index name `llm_semantic_cache`.

**When it's consulted:** at the very start of every turn, before the graph runs.

**When it's written:** after every real LLM response, so the next similar question gets served from cache.

---

## Layer 2 — Session Checkpointer (short-term, per-conversation)

Past the cache, the LangGraph graph takes over. It uses `AsyncRedisSaver` as its **checkpointer**, LangGraph's built-in way of persisting graph state between invocations.

Each conversation gets a **session ID** (a UUID). Every message you send saves the full message list for that thread to Dragonfly. Send the next message in the same session, and it loads that checkpoint and appends your new message, so the LLM gets the whole conversation history without you re-sending any of it.

**What it stores:** the full `AgentState` for the thread, every message in the conversation so far.

**Where it lives:** DragonflyDB (Redis). Keys are managed by `AsyncRedisSaver` and scoped to the `thread_id`.

**TTL:** sessions expire after `--ttl` seconds (default 24 hours, `86400`). The TTL refreshes on each read, so an active conversation stays alive. An idle one expires on its own.

**Resuming a session:** pass `--session <uuid>` when starting the agent. The checkpointer reloads the prior message history and picks up exactly where it left off.

---

## Layer 3 — Long-Term Memory Store (cross-session, extracted facts)

This is where the agent actually learns things about you across sessions. It uses `DragonflyRedisStore` (a patched `AsyncRedisStore`) as a **LangGraph store**: a key/value store with semantic search baked in.

Long-term memories aren't stored raw. An LLM extraction pass distills the conversation into structured entries: facts, preferences, topics, a summary. Each one becomes its own document under the namespace `("user", "long_term")`, keyed like `{session_id}_fact_<ts>_0`, `{session_id}_pref_<ts>_0`, and so on.

**When extraction runs:**
- **Every X (configurable) LLM response** during a session: an `asyncio` background task fires silently while you keep chatting. Watch for `[Background memory extraction scheduled]` in the console.
- **On exit:** a final synchronous extraction pass runs before the process terminates, so the session always gets fully committed.
- **After 30 minutes idle, if you never hit "End Session":** the background scheduler picks up the slack (see `new-capabilities.md` #3), so an abandoned tab doesn't just lose whatever facts were sitting in it.

**How memories get used at the start of a turn:** the `retrieve_memories` node runs before the `chat` node. It takes your latest message, embeds it, and runs a semantic similarity search against the long-term store (top 3 results). Matching memories get injected into the system prompt as bullet points under "Relevant context from past sessions." The LLM answers with that context already in hand.

**What it stores:** plain-text snippets, each with `text`, `session_id`, and `ts` fields. `text` is also vectorized so semantic search actually works.

**Where it lives:** DragonflyDB, namespace `user.long_term` (stored as a TAG field for Dragonfly Search compatibility, see `dragonfly-skills.md`).

---

## The Data Flow, Turn by Turn

```
You type a message
        │
        ▼
┌───────────────────────┐
│  Semantic Cache check  │ ──── hit? ──▶ return cached response immediately
└───────────────────────┘
        │ miss
        ▼
┌───────────────────────┐
│  LangGraph invocation  │
│  (session checkpoint   │ ◀── loads prior messages from AsyncRedisSaver
│   restored)           │
└───────────────────────┘
        │
        ▼
┌───────────────────────┐
│  retrieve_memories     │ ──── semantic search ──▶ DragonflyRedisStore
│  node                  │     (top 3 relevant facts from past sessions)
└───────────────────────┘
        │
        ▼
┌───────────────────────┐
│  chat node             │ ──── LLM call with history + retrieved memories
└───────────────────────┘
        │
        ├──▶ cache.store(prompt, response)  [write to semantic cache]
        ├──▶ checkpoint saved               [AsyncRedisSaver writes new state]
        └──▶ every Xth turn (configurable): background extraction ──▶ DragonflyRedisStore
```

---

## Configuration Reference

| Flag | Default | Effect |
|---|---|---|
| `--session <uuid>` | new UUID | Resume a prior session |
| `--ttl <seconds>` | `86400` (24h) | Session checkpoint TTL |
| `--threshold <float>` | `0.15` | Semantic cache similarity threshold (lower = stricter) |
| `--no-background` | off | Disable mid-session background extraction |
| `-H / -p` | `localhost:7900` | DragonflyDB connection (agent) |

The semantic cache and the agent share the same Dragonfly connection by default, but nothing stops you from pointing them at separate instances if that ever makes sense for your setup.
