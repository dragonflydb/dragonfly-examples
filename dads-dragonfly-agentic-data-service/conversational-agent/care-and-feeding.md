# 🐉 Care & Feeding of the Dragonfly Harness

This doc is the "how does this beast actually work" reference for four load-bearing
systems in this app: **datasets**, **client exposure**, **knowledge seeding**, **tool-use
efficacy**, and **auditing**. Read it before you touch `agent.py` at 2am. Diagrams included
because nobody reads 4,000 lines of Python for fun.

> Every file:line pointer below was true as of this writing. Code drifts — if a pointer looks
> stale, `grep` beats trust.

---

## 1. 📊 Dataset wiring — how a pile of JSON becomes a search index

There is **no static dataset registry** in this codebase. Datasets are whatever `FT.*` search
indexes happen to exist in the live Dragonfly instance at the moment someone asks. That's
the whole philosophy: discover live, don't hardcode.

Only one dataset family actually gets *built* by scripts in this repo:

| Script | Does what |
|---|---|
| `build_search_index.py` | Scans every `review:*` JSON doc, walks its fields, **infers** a schema (TAG / TEXT / NUMERIC / VECTOR) from the live data, then `FT.CREATE`s `idx_musicequipment_reviews` |
| `add_embeddings.py` | Computes a 768-dim `sentence-transformers/all-mpnet-base-v2` vector from `$.reviewText` and writes it to `$.embedding` on every doc |

The schema inference is the fun part — no human writes a field list:

```
bool in types?          → TAG
int/float only?         → NUMERIC
string, has whitespace? → TEXT        (bare words → TAG instead)
flat numeric array,
  len >= 8?             → VECTOR (HNSW, DIM=<observed>, COSINE)
anything else           → TEXT (with a warning)
```

The other two dataset families you'll see in chat — `idx_zoo_revenue` and the `idx_takearide_*`
seven-index family — are **not built by anything in this repo**. They're pre-seeded externally
(a notebook, per `knowledge/builtin/glossary/datasets.md`) and this app only ever *reads* them.
Don't go looking for a `build_takearide_index.py` — it doesn't exist, and it doesn't need to.

```mermaid
flowchart LR
    A["raw review:* JSON docs\nalready in Dragonfly"] --> B["build_search_index.py\nwalks fields, infers types"]
    B --> C["FT.CREATE idx_musicequipment_reviews"]
    C --> D["add_embeddings.py\nencodes reviewText → 768-dim vector"]
    D --> E["$.embedding written back\nonto every review:* doc"]
    E --> F(("index now has\na VECTOR field too"))

    G["idx_zoo_revenue /\nidx_takearide_* "] -. "seeded by an\nexternal notebook,\nnot this repo" .-> H(("just shows up\nin FT._LIST"))
```

### How a dataset gets *exposed* once it exists

1. **Discovery** — the app lists indexes live (think `FT._LIST` under the hood), no cache of
   truth, no YAML config.
2. **Topic text** — `_dataset_topic_text()` (`agent.py:489`) builds a terse blob from the
   index name + field names + (optionally) a librarian-written description.
3. **Dataset picker gate** — at session start the user picks which datasets they care about.
   After that, `check_dataset_scope()` (`agent.py:669`) cosine-matches each new message
   against every selected dataset's topic vector; below `DATASET_TOPIC_SIMILARITY_THRESHOLD`
   (`settings.py:195`, default `0.30`) **or** a literal tag-keyword hit
   (`_message_matches_tag_keywords`, `agent.py:558`), the message doesn't get routed to that
   dataset at all. This is what stops "how many rides in Paris" from accidentally querying the
   zoo revenue index.
4. **Librarian polish** — `set_dataset_description()` (`agent.py:758`) lets a librarian attach a
   human-written description that gets folded into the topic text (and busts the cached topic
   embedding) so fuzzy, under-named indexes route correctly.

---

## 2. 🚪 Client exposure — all the doors into this thing

There isn't one way in. There are **five**, each with different muscle:

```mermaid
flowchart TB
    subgraph Humans
        U1["Regular chat user\n/u/&lt;id&gt;/chat/&lt;session&gt;"]
        U2["Data librarian\n/librarian dashboard"]
    end
    subgraph Programmatic
        P1["JSON API caller\n(Bearer API key)"]
        P2["External agent\n(Claude Code / Desktop)\nvia inbound_mcp.py"]
        P3["Any MCP client\nvia mcp/src/dfly_mcp"]
    end

    U1 -->|"role=user\nonly sql_query tool bound"| AGENT["agent.py\nLangGraph tool-calling loop"]
    U2 -->|"role=librarian\nfull DragonflyDB toolset"| AGENT
    P1 -->|"POST /u/&lt;id&gt;/api/chat/&lt;session&gt;\nAuthorization: Bearer &lt;key&gt;"| AGENT
    P2 -->|"stdio JSON-RPC,\nruns this app's OWN agent\nfor an external caller"| AGENT
    AGENT --> DFLY[("Dragonfly")]
    P3 -->|"generic tool server,\nFT.SEARCH / HYBRID / redis_command / etc"| DFLY
```

The thing that trips people up: **`inbound_mcp.py` and `mcp/src/dfly_mcp/` face opposite
directions** (see `inbound_mcp.py:1-5`, literally spelled out in its module docstring):

- `mcp/src/dfly_mcp/` is this app's **outbound** client *onto* Dragonfly — a generic toolbox
  (`ft_search`, `vector_search`, `hybrid_search`, `sql_query`, `redis_command`, …) that
  `agent.py` itself calls, and that you could also point any other MCP client at directly.
- `inbound_mcp.py` is the **inbound** door — it exposes *this harness's own chat agent* over
  stdio so an external agent (Claude Code, Claude Desktop) can consult it exactly the way a
  human uses the chat UI. It's not a toolbox, it's a front door.

### Role gating — who gets what tool

```python
# agent.py:282
def filter_tools_for_role(tools, role: str):
    if role == "librarian":
        return tools
    return [t for t in tools if t.name == "sql_query"]
```

Translation: a regular chat user, even in tool mode, only ever gets **`sql_query`** (read-only,
translated to `FT.SEARCH`/`FT.AGGREGATE` under the hood). The full toolbox — `redis_command`
included — is **librarian-only**. Tool mode itself has to be explicitly switched on per message
with the `#DFLY-TOOL-ON` trigger string (`agent.py:304`); it's not silently always-on.

### The system prompt is channel-aware — this bug already happened once

`config["configurable"]["channel"]` (`"browser"` / `"api"` / `"inbound_mcp"` / `"cli"`) rides
into both graph implementations (`agent.py`'s `build_graph`, `app.py`'s `build_web_graph`)
alongside `tool_mode`/`thread_id`, and the `chat()` node reads it before assembling the system
prompt. The reason: `DFLY_TOOL_SYSTEM_NOTE` (`agent.py`) is shared, byte-identical text appended
to every tool-mode turn regardless of door — and a line in it once told the model about a
browser-only "Tools Form" button, which the model then dutifully suggested to JSON API and
inbound-MCP callers with no browser anywhere in sight. This isn't hypothetical: the comment
sitting above `DFLY_TOOL_SYSTEM_NOTE` already documents the *first* time this exact mistake
happened (the CLI used to carry its own copy referencing a web-only "Tool On" button). `DFLY_TOOL_SYSTEM_NOTE`
itself now stays fully channel-agnostic on purpose; the one genuinely host-specific line
(`BROWSER_TOOLS_FORM_HINT`) is appended only when `channel == "browser"`, in `build_web_graph`'s
`chat()` node — the one graph that actually serves that channel. A missing/unrecognized channel
defaults to *not* showing the hint, never the other way around: losing a UI convenience note is
cheap, telling a non-browser caller to click a button that doesn't exist isn't.

### Auth flavors

| Surface | Auth | Scope |
|---|---|---|
| Web chat UI | HTTP Basic (password) | Session-bound, role from account record |
| JSON API (`/u/<id>/api/chat/<session>`) | `Authorization: Bearer <api_key>` | Same role as the account the key belongs to — minted/rotated at `POST /u/<id>/api/key`, revoked at `/api/key/revoke` |
| `confirm_command` endpoint | Same Bearer key | The *only* way a non-read-only `redis_command` or a `sql_query` write (INSERT/UPDATE, librarian-only) ever actually runs (more in §5) |
| Inbound MCP (`inbound_mcp.py`) | Process-level (stdio) | Runs the agent as whatever role it's configured for |

**🚨 Gotcha — the librarian password is a hardcoded default, not generated:**
`DATA_LIBRARIAN_USERNAME`/`DATA_LIBRARIAN_PASSWORD` (`settings.py:234-235`) default to
`datalibrarian` / **`dlpass26`** if you never set those env vars. `_migrate_accounts()`
(`app.py:644-655`) seeds this as the first librarian account on every startup via
`create_account_if_missing` — but that function is a no-op the moment the account
record already exists (`agent.py:215-220`), so whatever `DATA_LIBRARIAN_PASSWORD`
happened to be set to on the *very first* startup against a given Dragonfly instance
is the real password forever after, even if you change the env var later. Rotate it
for real with `set_password` (`agent.py:231`), not by editing the env var. If you're
running the default and haven't rotated it, your librarian password is the literal
string `dlpass26` sitting in this repo's source — fix that before anything
production-facing.

---

## 3. 🧠 Knowledge seeding — teaching the agent how to behave

This is the "personality + house rules" layer, and it's dead simple once you see the split:

```mermaid
flowchart TB
    subgraph "knowledge/builtin/ (shipped, in git)"
        R1["tone/house_voice.md\nkind: rule"]
        R2["policy/no_fabrication.md\nkind: rule"]
        R3["glossary/datasets.md\nkind: fact"]
    end

    R1 & R2 & R3 -->|"python seed_knowledge.py\n(MANUAL — not auto-run!)"| STORE[("Dragonfly store\nsystem:knowledge:builtin")]
    LIB["Librarian UI\n/librarian/knowledge/add"] --> STORE2[("system:knowledge:curated")]

    STORE -->|"kind=rule"| BLOCK["get_static_knowledge_block()\nbaked into EVERY system prompt\n(cache-stable, same every turn)"]
    STORE2 -->|"kind=rule"| BLOCK
    STORE -->|"kind=fact, hybrid-searched\nper-turn vs user query"| FACT["_search_domain_facts()\nattached to the human turn,\nonly if score >= KNOWLEDGE_MIN_SCORE"]
    STORE2 -->|"kind=fact"| FACT
```

The **rule vs fact split is the whole design**: rules (house voice, hard policy) are "always
true," so they render once into a static block that's byte-identical every turn — that's what
keeps the prompt cache hot. Facts (reference material like the dataset glossary) only matter
*sometimes*, so they're hybrid-searched fresh every turn and only attached when relevant.
Mixing those up would nuke the prompt cache on every message (`settings.py:204-211`).

**🚨 Gotcha:** editing `knowledge/builtin/*.md` does nothing by itself. You have to manually run

```bash
python seed_knowledge.py [-U redis://host:7900]
```

afterward. There's no startup hook, no Docker entrypoint, no CI step that does this for you —
check, it's not wired in. The script even refuses to run if `settings.KNOWLEDGE_MANIFEST`
(`settings.py:223`) disagrees with what's actually on disk under `knowledge/builtin/`, so a
rogue file dropped into that tree can never get silently mistaken for shipped content.

Current shipped rules/facts, for reference:

- **`tone/house_voice.md`** *(rule)* — attribute every number to the tool that produced it
  ("numeric_aggregate returned 4312 rides," not "there are 4312 rides"); ask before guessing
  which dataset an ambiguous word like "revenue" means.
- **`policy/no_fabrication.md`** *(rule)* — every stat in tool mode must come from *this turn's*
  tool result. No reciting remembered numbers, no guessing when a tool call fails.
- **`glossary/datasets.md`** *(fact)* — what each index actually contains, surfaced only when a
  question's embedding is close enough to it.

A librarian can add more of either kind at runtime via `/librarian/knowledge/add` — no redeploy,
no script, just a form — and it's merged in identically alongside the builtin tier
(`agent.py:2907`, `agent.py:2936` both loop `for tier in ("builtin", "curated")`).

---

## 4. 🎯 Tool-use efficacy — the agent gets smarter at its own job

Every tool call the agent makes gets logged, scored, and — if it's good — turned into a hint
for the *next* similar question. This is a closed loop, not a one-shot log dump.

```mermaid
sequenceDiagram
    participant U as User
    participant A as agent.py
    participant TL as TOOL_LOG_INDEX_NAME
    participant D as decision:&lt;shape&gt; hash

    U->>A: "revenue by city last month"
    A->>A: _find_similar_tool_use()\nhybrid search (RRF) over TL,\nscoped to this user OR curated=1
    TL-->>A: top 3 similar past (tool, args, shape) hints
    A->>A: calls numeric_aggregate(...) using the hint
    A->>TL: _log_tool_use(success=True, shape=...)
    A->>D: _record_decision(): success count++<br/>confirmed at 3 organic successes
```

Key pieces, with the actual knobs:

- **The log** (`TOOL_LOG_INDEX_NAME` = `idx_tool_log`, `settings.py:144`) stores every call's
  `tool`, `args`, `shape` (a normalized fingerprint of the call), `success`, `user_id`, and
  `curated` flag.
- **`_find_similar_tool_use`** (`agent.py:1866`) hybrid-searches that log — **RRF fusion**
  (`constant=60`), not Linear, because this corpus is small and TTL'd and only *relative order*
  matters, not an absolute confidence score. It scopes hits client-side to `user_id == this
  user OR curated == 1` — the old pure-KNN version leaked one account's real table/column
  names as "preferred" hints to every other account; this fixed that leak.
- **Trust escalation** (`_record_decision`, `agent.py:1691`): an organic success only gets
  marked `"confirmed"` after `TOOL_LOG_CONFIDENT_COUNT` (default **3**, `settings.py:149`)
  successes of the same shape. A **librarian-curated** example skips the threshold entirely and
  is marked `"librarian_approved"` immediately — a human vetting it by hand outranks any amount
  of organic repetition, and that status is never downgraded back to `"confirmed"`.
- **Failures never create a trust record**, they only dent an existing one
  (`corrections` + `last_corrected_at`) — one bad run isn't evidence of a pattern, only
  evidence against one already established.

**Example — how a librarian "teaches" a good query:** they run a query in `/librarian`, confirm
it's correct via `/librarian/sample_queries/confirm`, which calls `log_librarian_sample()`
(`agent.py:1850`) → `curated=True` all the way down. The very next similar user question gets
that shape surfaced as a strongly-worded hint, day one, no warm-up period.

---

## 5. 🔍 Auditing — the safety rails and the paper trail

Two separate concerns here: **stopping bad commands before they run**, and **reviewing what
already happened**.

### Stopping bad commands

`redis_command` (librarian-only, full escape-hatch tool) is gated by a **default-deny
allowlist** of read-only verbs (`_REDIS_READ_ONLY_VERBS`, `agent.py:694`: `GET`, `FT.SEARCH`,
`SCAN`, etc.). Anything not on that list — any write, anything destructive, anything the gate
doesn't recognize — gets intercepted *before* the tool ever executes
(`redis_command_confirmation_message`, `agent.py:708`) and the model is told:

> `'<command>' was not run. redis_command needs a human to confirm it first, outside this
> chat — POST /u/<user_id>/api/chat/<session_id>/confirm_command with …`

That confirm endpoint is a route **the chat model has no way to reach itself** — it's a real
human-in-the-loop gate, not a flag the model could just flip on its own say-so. Why checked
*before* the tool runs instead of inside it? Because FastMCP masks a tool-raised exception into
plain text instead of an error status, so a same-call check couldn't reliably stop the agent's
retry loop from treating a blocked write as just another flaky failure to retry.

```mermaid
flowchart LR
    M["Model calls\nredis_command(FLUSHALL)"] --> G{"verb in\nREAD_ONLY_VERBS?"}
    G -- yes --> RUN["executes immediately"]
    G -- no --> BLOCK["blocked, message tells user\nto hit /confirm_command"]
    BLOCK --> H["Human reviews, then:\nPOST .../confirm_command"]
    H --> RUN2["now it runs —\nmodel never had the keys"]
```

### Reviewing what already happened

The **`/librarian` dashboard** is the audit console. Real surfaces, not hypothetical:

| Route | What it audits |
|---|---|
| `/librarian/decisions` | Every `(tool, shape)` trust record — status (`confirmed` / `librarian_approved`), confirmation count, correction count, timestamps. `/librarian/decisions/<shape>/reset` lets you nuke a bad trust record. |
| `/librarian/sample_queries` | Pending vs. confirmed curated examples — the human-review queue feeding §4. |
| `/librarian/knowledge` | Every curated rule/fact currently live, addable/deletable. |
| `/librarian/sessions/users` | Who has sessions, with a trim action. |
| `/librarian/shared` | Shared chat entries, with unshare. |
| `/librarian/scheduler/jobs` | Background jobs, cancelable. |

For lower-level tracing, `TOOL_CALL_STDOUT_LOG` (`settings.py:152`, env-gated, **off by
default**) prints raw tool-call debug lines to stdout — about a dozen call sites across
`agent.py`. It's forced to `"false"` unconditionally at the very top of `inbound_mcp.py`
(before any other import), because that process's stdout *is* the MCP JSON-RPC stream itself —
a stray debug print there would corrupt the protocol, not just clutter a log.

---

## 6. 🧪 Exercising the choreo dispatch flow — `api_client_demo.py`

*(See `choreographer-proposal.md` for the full design — this is §17's deliberately minimal
first slice, one client door (the JSON API) routed through streams, not the whole proposal.)*

The JSON API chat route (`POST /u/<user_id>/api/chat/<session_id>`) no longer calls the agent
directly. It submits the turn onto a Dragonfly stream owned by that session
(`choreo.submit_request`), one of a pool of `cg_agent` workers (`choreo.run_agent_worker`,
started at app boot, `API_WORKER_COUNT` of them) picks it up and runs the exact same
`_handle_chat_turn` the browser route calls, and the caller blocks on
`choreo.wait_for_response` until the answer lands — on both the durable response stream and a
short-lived reply list. That's what makes a crashed or delayed worker *recoverable* instead of
the request silently vanishing: a handler that raises leaves its entry unacked in `cg_agent`'s
pending-entries list (`XPENDING`), not lost.

Every answer from that POST — the reply and the 504 timeout alike — now carries the
`request_id` the turn was submitted under, plus a `status` (`ok`, `error`, or `pending` on the
timeout). That's the handle for `GET /u/<user_id>/api/chat/<session_id>/result/<request_id>`,
which reads the stored answer back without consuming it, as often as you like, whether or not
the original POST is still blocked: the point is a caller whose connection dropped mid-wait can
still collect the turn it already paid for. **Named limitation:** `{"status": "pending"}` means
only "no answer stored under this request_id" — a turn still running and a `request_id` that was
never submitted (or whose answer's TTL, `REQUEST_TIMEOUT_S`, has expired) look identical.

`api_client_demo.py` (lives in `conversational-agent/`, next to `choreo.py`) is a reusable CLI
that drives exactly this path end to end and reports what Dragonfly actually did, not just the
HTTP reply: whether the session landed in `choreo.ACTIVE_SESSIONS_KEY`, the real request/response
stream entries it produced, and `cg_agent`'s pending count on the request stream.

**Run it with `uv`:**

```bash
cd conversational-agent
source venv/bin/activate   # if not already active
uv run api_client_demo.py "how many reviews are there?"
```

First run against a never-seen `--user` creates the account, mints an API key automatically, and
prints it (`--user`/`--password` default to `choreo-demo`/`choreo-demo-pw` — override for a real
account; the key is only echoed when freshly minted, not when you pass `--key` yourself).
Useful variations:

```bash
# Reuse one session across runs instead of a fresh one each time
uv run api_client_demo.py --session demo-1 --tool-mode "list the search indexes"

# Assisted mode: converse normally; the agent decides each turn whether to look the
# answer up, and the reply's lookup_question shows the standalone question it looked up
uv run api_client_demo.py --session demo-2 --assisted-mode "which instrument has the most reviews?"
uv run api_client_demo.py --session demo-2 --assisted-mode "and how many of those are 5 stars?"

# Skip account creation/minting, use a key you already have
uv run api_client_demo.py --key AbCdEf123... "second turn, same key, new session"

# Point at a non-default host/port, or a non-default Dragonfly
uv run api_client_demo.py --base-url http://localhost:9026 --redis-url redis://localhost:6399 "..."
```

`--no-choreo-state` skips the Dragonfly state dump and prints only the HTTP round trip, for a
plain smoke test of the route itself.

**Answering a `sql_wizard` interrupt.** In tool mode, the agent won't guess which table an
ambiguous question like "how many reviews are there" means — it replies with `"Pick a table and
columns to continue"` plus a `wizard.tables` list instead of running anything (`app.py`'s
`chat()` node). Resolve it by resending the *same* question, same session, with
`--sql-wizard-table`/`--sql-wizard-columns` (comma-separated; at least one must be a real column
on that table, or the server rejects it — `GET .../api/chat/<session_id>/sql_wizard/columns?table=<table>`
has the real names if you don't already know them):

```bash
uv run api_client_demo.py --session demo-1 --tool-mode \
    --sql-wizard-table idx_musicequipment_reviews --sql-wizard-columns asin,overall \
    "how many reviews are there?"
```

### Making dispatched calls searchable — the auditor and `idx_audit`

Those request and response streams are durable, but a stream is not queryable: until now the
only way to ask "which tool-mode API calls errored yesterday, and how slow were they" was to
replay raw entries by hand. `auditor.py` closes that. It reads *both* streams of every active
session under its own consumer group, **`cg_auditor`** — a second independent reader of the same
facts, not a second worker competing with `cg_agent` for them — and folds each request/response
pair into one JSON document per `request_id` at `dflyrissystemharness:audit:<request_id>`,
indexed as **`idx_audit`**. One auditor task runs, started in `app.py`'s `__main__` block beside
the `cg_agent` workers. Deliberately one, not `API_WORKER_COUNT` of them: each document is
read-modify-written whole, which is lock-free only while a single consumer owns it.

A document carries the request side (`request_id`, `session_id`, `channel`, `actor`, `variant`,
`tool_mode`, `prompt`, `sql_wizard_table`, `submitted_at`), the response side (`outcome` —
`pending` until answered, then `ok` or `error` — plus `reply`, `error`, `produced_at`), a
computed `latency_ms`, and 768-dim `prompt_vector` / `reply_vector` embeddings indexed as
`prompt_vec` / `reply_vec`. The two events can arrive in either order and either can be
redelivered; the merge converges on the same document regardless.

**This is the first `ON JSON` index in the harness carrying `VECTOR` fields** — `idx_tool_log`
and the semantic cache are both `ON HASH`. It works on Dragonfly 1.39.0 (FLAT/FLOAT32/COSINE,
matching `idx_tool_log`'s proven choice). One sharp edge if you ever extend the schema: a JSON
document with an *empty array* at a VECTOR path is dropped from the index **entirely**, not just
from that field's KNN. That's why a still-pending call omits `reply_vector` rather than seeding
it to `[]`.

Query it like any other table — `sql_query` translates straight through to `FT.SEARCH` /
`FT.AGGREGATE`:

```sql
SELECT request_id, channel, outcome, latency_ms FROM dflyrissystemharness:idx_audit
  WHERE tool_mode = 1 ORDER BY submitted_at DESC LIMIT 10

SELECT outcome, COUNT(*) AS n FROM dflyrissystemharness:idx_audit GROUP BY outcome
SELECT request_id, actor, error FROM dflyrissystemharness:idx_audit WHERE outcome = 'error'
```

Or search it semantically, keyword and vector fused in one pass, via `hybrid.py` — the same
wrapper the agent's own retrieval uses. Pass `prompt_vec` explicitly; the index has two vector
fields, so nothing can auto-detect which one you mean:

```python
text = "how many reviews are there?"
hits = await hybrid.hybrid_search(
    redis_client, AUDIT_INDEX_NAME, text=text, vector_field="prompt_vec",
    vector=np.array(_vectorizer.embed(text), dtype=np.float32).tobytes(),
    fusion=hybrid.Linear(alpha=0.3, beta=0.7),
    load_fields=["request_id", "prompt", "outcome", "latency_ms"], limit=5)
```

Swap `prompt_vec` for `reply_vec` to search what the agent *said* instead of what it was asked.
The `hybrid_search` *MCP tool* (`mcp/src/dfly_mcp/tools/vector.py`) can reach this index too, as
of the fix described in `mcp/README.md`'s own hybrid-search section — it used to send `VSIM` a
whole KNN bracket expression where Dragonfly wants a bare `@field`, failing identically against
every index including `idx_tool_log`, not something specific to `ON JSON`.

Documents expire after `TOOL_LOG_TTL_SECONDS` (one year), re-`EXPIRE`d on every write so the
clock runs from a document's last update rather than its first. That cap is a decision, not an
oversight: the audit record must not grow without bound the way the underlying request/response
streams currently do.

### The inbound MCP door — its own registry, its own group

`inbound_mcp.py`'s `ask` and `ask_guided` now take the same route as the JSON API: submit the
turn onto the session's request stream, block on the reply list, let a worker run it and
publish the answer. Same recoverability, same `idx_audit` row. But they run under their **own**
registry (`choreo.MCP_ACTIVE_SESSIONS_KEY`) and their **own** consumer group (`cg_mcp_agent`),
not app.py's `ACTIVE_SESSIONS_KEY`/`cg_agent`.

That separation is load-bearing. These are two separate OS processes against one Dragonfly, and
the registry is a plain unfiltered `SET` — a worker pool `SMEMBERS` it and claims whatever it
finds. Share one registry and app.py's four `cg_agent` workers would discover inbound-MCP
sessions and run `handle_api_request` → `_handle_chat_turn` against them: API-door bookkeeping
aimed at a process that wants none of it, including in-memory session dicts belonging to the
*other* process, scheduler re-arming for a job kind `inbound_mcp` never registers a handler for,
and the long-term memory extraction `inbound_mcp` deliberately never does. Nothing raises. You
would simply get the wrong semantics, silently and intermittently, depending on which worker won
the race for that entry. Isolation at discovery level is the fix: app.py's workers never
enumerate these sessions at all.

The auditor is the deliberate exception — `cg_auditor` unions *both* registries, so `idx_audit`
covers both doors with no schema or query change. Every `sql_query` and `hybrid_search` example
above already works against inbound-MCP rows; `channel = 'inbound_mcp'` is just a real value now
alongside `'api'`. One wrinkle worth knowing: an inbound-MCP request entry carries an explicit
`tool_mode` field on the stream, because `ask`'s `tool_mode` is a real boolean parameter and
there is no `#DFLY-TOOL-ON` sentinel in the text to sniff for. The auditor prefers that field
when it is present and falls back to sentinel-sniffing only for entries without it.

The deterministic no-LLM tools — `describe_table`, `list_datasets`, `search_knowledge`,
`list_decisions` — deliberately stay on the direct path. There is nothing to recover from a
sub-second deterministic read, and an audit row for one would tell you nothing the call itself
doesn't.

---

## TL;DR cheat sheet

```
Dataset shows up out of nowhere?        → it's live FT._LIST, no registry. Check FT.INFO yourself.
Edited knowledge/builtin/*.md?          → run `python seed_knowledge.py`, it's NOT automatic.
Want the agent to "learn" a good query? → have a librarian confirm it in /librarian/sample_queries.
Model wants to run a write command?     → it can't, alone. Human hits /confirm_command.
Want to see what the agent's been up to?→ /librarian/decisions is your audit log.
Chat user asking for raw Redis access?  → not happening, role=user only ever gets sql_query.
Want to poke the new choreo API flow?   → uv run api_client_demo.py "<prompt>" (see §6).
Which API calls were slow, or errored?  → sql_query over idx_audit (see §6, the auditor).
```

Stay hydrated. Don't `FLUSHALL` in prod. 🐉
