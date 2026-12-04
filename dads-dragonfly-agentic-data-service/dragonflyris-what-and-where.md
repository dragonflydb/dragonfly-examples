# DragonFlyris — what it is, and where to find everything

**DragonFlyris** is the nickname for this repo: a context-management framework for LLM agents
built on top of DragonflyDB, delivering semantic caching, multi-layer memory, knowledge seeding,
and data retrieval through MCP tooling. If you're new here, this doc is the map — it doesn't
replace the other docs in this repo, it tells you which one to open next.

---

## 1. Where the code lives

- **Repo:** `https://github.com/owentechnologist/dragonfly-harness.git` (remote `origin`)
- **Local checkout:** this directory
- **Branch holding the current code (DragonFlyris, the stuff this doc describes): `main`.**
  `main` used to point at a different, unrelated project (an earlier search-index/
  semantic-routing experiment over "zoo revenue" data) with no shared commit history with this
  codebase. That old history hasn't been deleted — it's preserved under the branch
  `zoo-revenue-legacy` — but `main` itself was force-updated to point at this codebase's history
  (formerly developed on a branch called `local-master`, which still exists on GitHub as a
  duplicate of `main` for now). Just clone and check out `main` as usual; you don't need
  `local-master` or any special branch argument anymore.

```bash
git clone https://github.com/owentechnologist/dragonfly-harness.git
cd dragonfly-harness
git checkout main   # this is now DragonFlyris; the old search-index project lives on
                     # as the zoo-revenue-legacy branch
```

## 2. Reading order for a newbie

Read these in this order; each one goes deeper than the last.

1. **`README.md`** (repo root) — setup and launch instructions: installing `uv`, starting the
   local `vllm` model server, launching the webapp, and loading the three example datasets
   (musical-instrument reviews, zoo revenue, and the CockroachDB-CDC-fed `takearide` rideshare
   data).
2. **`dragonfly-skills.md`** (repo root) — give this to any LLM (including Claude) as context
   before it writes code against this Dragonfly instance. Encodes Dragonfly-vs-Redis
   architecture gotchas, data patterns, cluster/tiering notes, and anti-patterns. The project's
   `CLAUDE.md` requires this file be used for any work in this repo — it's the ground truth for
   "how does Dragonfly actually behave."
3. **`why-dragonfly.md`** (repo root) — the case for *why* this whole harness is built the way
   it is: how Dragonfly's multi-threaded, shared-nothing engine is what makes deduping, cache-
   aside, vector/hybrid search, fast exposed retrieval, and live-updatable agent knowledge all
   affordable to run on every single turn. Read this for the architectural "why," not the "how."
4. **`conversational-agent/care-and-feeding.md`** — the deep-dive architecture reference: how
   datasets get discovered and exposed, the five doors into the agent, how the knowledge base
   seeds agent behavior, how the agent builds trust in its own tool-use over time, and the
   write-confirmation audit trail. Has diagrams. Read this before touching `agent.py`.
5. **`conversational-agent/memory-guide.md`** — how the three memory layers (semantic cache,
   session checkpoint, long-term store) interact turn by turn.
6. **`conversational-agent/new-capabilities.md`** — feature-by-feature changelog with working
   `curl` examples for the JSON API, the write-confirmation gate, and the inbound MCP server.
7. **`mcp/README.md`** and **`mcp/JOIN_WORKFLOW.md`** — the outbound MCP toolbox
   (`dfly-mcp`) that the agent itself uses to talk to Dragonfly, including a full worked example
   of building a cross-index join.

## 3. Launching the stack

Full detail is in `README.md`; summary:

```bash
cd conversational-agent
uv venv venv --python 3.12 --seed
source venv/bin/activate
export VLLM_TARGET_DEVICE=empty
uv tool install vllm-mlx
uv pip install -r requirements.txt

# terminal 1 — local model server
./vllm_launch_with_app.sh

# terminal 2 — webapp + agent (points at your Dragonfly instance)
source venv/bin/activate
./launch.sh -H localhost -p 6379 -s yourpassword
```

The webapp serves on **port 9026**. Open it, create a user, and start a session.

## 4. Populating Dragonfly with interesting data

Three independent datasets, each demonstrating something different:

| Dataset | How it gets in | What it shows off |
|---|---|---|
| Musical-instrument reviews (`review:*`) | `uv run ../load_reviews.py`, then `uv run ../add_embeddings.py`, then `uv run ../build_search_index.py` (all from `conversational-agent/`, venv active) | Automatic schema inference (`build_search_index.py` infers TAG/TEXT/NUMERIC/VECTOR from live data — no hand-written field list) plus vector embeddings for semantic search |
| Zoo revenue (`idx_zoo_revenue`) | External Jupyter notebook — see `dfJupyterBookWorkshop` repo, run the `DFLY_ZOO_REVENUE` cells | Stream events converted to indexed hashes; numeric aggregation (`zoo_revenue_totals_by_item`) |
| Rideshare data (`idx_takearide_*`, 7 indexes) | A CockroachDB (CRDB) instance + Change Data Capture feed into this Dragonfly instance — setup is in the sibling `FunWithDragonflyDB` repo; `FT.CREATE` statements for all 7 indexes are in `README.md`'s collapsed "additional instructions" section | Cross-index joins (see `mcp/JOIN_WORKFLOW.md`), SQL-style querying over JSON |

None of these datasets are hardcoded into the app — it discovers whatever `FT.*` indexes exist
live in Dragonfly at session-start time. If you build your own index, it shows up too.

## 5. Calling the harness via the API

Every account gets a JSON API as an alternative to the browser. Mint a key once (needs your
password, not the key — so a leaked key can't re-mint itself):

```bash
curl -u owen:mypassword -X POST http://localhost:8080/u/owen/api/key
# {"api_key": "AbCdEf123..."}
```

Then talk to the agent. `session_id` is whatever you want — it auto-registers on first use:

```bash
curl -X POST http://localhost:8080/u/owen/api/chat/my-session-1 \
  -H "Authorization: Bearer AbCdEf123..." \
  -H "Content-Type: application/json" \
  -d '{"input": "how many rows are in the reviews dataset?", "tool_mode": true,
       "datasets": ["idx_musicequipment_reviews"]}'
```

`tool_mode: true` is the API's equivalent of the "Manual-Query-Mode" button in the browser — without it,
the agent answers from context/memory only and never queries Dragonfly.

`"assisted": true` (`api_client_demo.py --assisted-mode`) is the alternative to `tool_mode` (the browser's "Assisted-Query-Mode"): the
caller just converses, and each turn the agent rewrites the message as a standalone question and
looks it up only if it's about the session's datasets, keeping the conversation history either
way. A reply that did a lookup carries `lookup_question`. Sending both is a `400`.

`datasets` sets which datasets this session may query: a list of dataset names, or `"all"`
for every dataset that exists when the session starts. It is required on a session's first
request (without it the reply is a `409`) and fixed from then on, so later requests can leave
it out. Sending a different list later also gets a `409`.

If the agent attempts a write or an unrecognized `redis_command` verb, it comes back blocked,
with the exact command to confirm:

```bash
curl -X POST http://localhost:8080/u/owen/api/chat/my-session-1/confirm_command \
  -H "Authorization: Bearer AbCdEf123..." \
  -H "Content-Type: application/json" \
  -d '{"command": "SET", "args": ["foo", "bar"]}'
```

This route is reachable only by a human with the API key — the model itself has no path to it.

## 6. What's exposed over MCP (and which direction it faces)

Two MCP servers exist here, and they point in **opposite directions** — easy to mix up:

- **`mcp/src/dfly_mcp/` — outbound.** This is this app's own toolbox *onto* Dragonfly. `agent.py`
  calls these tools internally, and any other MCP client can point at this server directly to
  get the same toolbox. Tool families: `ft_search` / `ft_aggregate` / `numeric_aggregate` /
  `tag_values` / `search_text` / `search_numeric` / `search_tag` / `search_geo` /
  `search_geoshape` / `build_filter_query` (keyword & structured search), `vector_search` /
  `hybrid_search` (semantic + keyword fusion), `sql_query` / `sql_write` (SQL-to-RediSearch
  translation, writes gated), `find_join_candidates` / `build_join_index` / `query_via_join`
  (cross-index joins, since Dragonfly has no native JOIN), `topk_*` (Top-K probabilistic
  counting), `run_readonly_lua`, and `redis_command` (raw escape hatch, read-only verbs only
  run immediately — anything else needs human confirmation, see §5).
- **`inbound_mcp.py` — inbound.** This exposes *this harness's own chat agent* over stdio, so an
  external agent (Claude Code, Claude Desktop, or any MCP client) can consult DragonFlyris the
  way a human uses the chat UI. It authenticates once at startup with an API key and exposes:
  `ask` (freestyle conversation), `ask_guided` + `describe_table` (pin down the table/columns
  before asking, instead of letting the model guess), `search_knowledge`, `list_datasets`, and
  `list_decisions` (librarian accounts only). It does **not** feed anything back into long-term
  memory — it's read/consult access, not a third place facts get written from.

Config for the inbound server (point your MCP client at it):

```json
{
  "mcpServers": {
    "dragonflyris": {
      "command": "/path/to/conversational-agent/venv/bin/python",
      "args": ["inbound_mcp.py", "-U", "redis://localhost:6379"],
      "env": {
        "DFLY_USER_ID": "owen",
        "DFLY_API_KEY": "AbCdEf123..."
      }
    }
  }
}
```

## 7. Feature tour

- **Users & sessions** — accounts have a `role` (`user` or `librarian`) that determines the tool
  list before a single tool call runs: regular users get `sql_query` only (read-only, even in
  tool mode); librarians get the full toolbox including `redis_command`. Sessions are
  UUID-keyed conversation threads; resume one with `--session <uuid>` (CLI) or by reusing the
  same `session_id` (API/browser). See `care-and-feeding.md` §2 for the full auth/role table.
- **Shared memory** — three independent layers, detailed in `memory-guide.md`:
  1. **Semantic cache** (session + user scoped) — near-duplicate prompts get served a cached
     response instead of a new LLM call.
  2. **Session checkpoint** (`AsyncRedisSaver`) — full message history per thread, TTL'd,
     refreshed on each read.
  3. **Long-term store** (`DragonflyRedisStore`) — LLM-extracted facts/preferences/summaries,
     semantically searched and injected into the system prompt at the start of each turn.
- **Semantic caching** — see layer 1 above. Deliberately disabled in tool mode, since tool-mode
  questions are assumed to always want fresh data rather than a cached answer.
- **Tool use** — every tool call gets logged with a normalized "shape"; a shape that succeeds
  three times organically (or once, librarian-confirmed) becomes a trusted hint surfaced to
  future similar questions. Failures dent trust, they never build it. Full mechanics in
  `care-and-feeding.md` §4.
- **Long-term knowledge & data retrieval** — two distinct things that both feed the system
  prompt: the **grounding knowledge base** (`knowledge/builtin/*.md`, seeded via
  `seed_knowledge.py` — "rules" always apply and stay prompt-cache-stable, "facts" are
  hybrid-searched per turn and attached only when relevant), and the **long-term memory store**
  described above (facts about *you*, not house rules). Datasets themselves are retrieved live
  via the outbound MCP toolbox (§6) — nothing about available data is hardcoded.
