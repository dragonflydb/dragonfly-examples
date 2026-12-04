# DADS Blueprint

**Dragonfly Agentic Data Service** · companion drawing set for dragonfly-harness

Five doors in. One locked dataset scope. One deterministic tool layer out.

Plans, sections and door-by-door workflows for the user journey: select datasets →
assess & route the prompt → deliver data through gated tools.

This file is the Markdown edition of the *DADS Doors Deck* slides. Each sheet below is one
slide. Diagrams are redrawn in Mermaid, and each sheet's speaker notes appear as its
*Narration*.

| Part | Sheets | What it covers |
|---|---|---|
| 1. Orientation | A-00, A-01, A-02 | What DADS is, its five doors, and how a request moves through the building. |
| 2. The doors | D-01 to D-05 | Door-by-door workflows for browser, librarian, JSON API, inbound MCP and direct MCP. |
| 3. The user journey | J-01 to J-03 | Select datasets, assess and route the prompt, deliver through gated tools. |
| 4. Under the floor | M-01, M-02 | The stream choreography and the tool-trust loop. |
| 5. Summary | J-04, S-01 | The journey end to end, and the door schedule. |

---

## Part 1 · Orientation

### Sheet A-00 · Cover sheet

*Elevation: five entrances, one foundation.* A classical building with five arched doors,
marked A to E, all standing on the same steps.

> **Narration.** DADS is the Dragonfly Agentic Data Service. This companion set shows the
> five ways in, what each door's workflow looks like, and the user journey every request
> shares: datasets selected, prompt assessed and routed, data delivered deterministically
> through the tool layer.

### Sheet A-01 · Floor plan · five doors, one core

Every entrance leads to the same agent core and the same gated tool layer on Dragonfly.

```mermaid
flowchart LR
    A["A · Browser chat<br/>/u/&lt;id&gt;/chat · people"] --> CORE
    B["B · Data librarian<br/>/librarian · curators"] --> CORE
    C["C · JSON API<br/>Bearer key · scripts & apps"] --> CORE
    D["D · Inbound MCP<br/>inbound_mcp.py · other agents"] --> CORE
    CORE["DADS agent core<br/>LangGraph · cache · memory · routing"] --> TOOLS
    E["E · Direct MCP<br/>dfly-mcp toolbox · no agent"] -- bypass --> TOOLS
    TOOLS["Tool layer<br/>scope · role · write · size gates"] --> DF
    DF[("Dragonfly<br/>search indexes · vectors · streams · memory")]
```

> **Narration.** Five doors: browser chat for people, the librarian dashboard for
> curators, the JSON API for code, the inbound MCP server for other agents, and the
> dfly-mcp toolbox for any MCP client. Doors A to D enter the agent core; door E goes
> straight to the tool layer. All of them stand on Dragonfly.

### Sheet A-02 · Section A–A · the request path

Read the building top to bottom.

| Level | Floor | What happens there |
|---|---|---|
| L4 | Doors | A Browser · B Librarian · C JSON API · D Inbound MCP · E Direct MCP |
| L3 | Queue | Choreo streams: `XADD session:<id>:requests` → worker groups → `BLPOP` reply |
| L2 | Routing | Agent core: cache check · dataset topic gate · mode routing |
| L1 | Tools | Tool layer: `sql_query` · `ft_search` · `hybrid_search` · `join` · `topk` |
| L0 | Foundation | Dragonfly (rows flow back up to the tool layer) |

```mermaid
flowchart TD
    subgraph L4["L4 · Doors"]
        A[A Browser]
        B[B Librarian]
        C[C JSON API]
        D[D Inbound MCP]
        E[E Direct MCP]
    end
    A & B & C & D --> Q["L3 · Choreo streams<br/>XADD session:&lt;id&gt;:requests → worker groups → BLPOP reply"]
    Q --> R["L2 · Agent core<br/>cache check · dataset topic gate · mode routing"]
    R --> T["L1 · Tool layer<br/>sql_query · ft_search · hybrid_search · join · topk"]
    E -- "no LLM" --> T
    T --> DF[("L0 · Dragonfly")]
    DF -- "rows ↑" --> T
```

**General notes**

1. Doors differ only on the top floor.
2. Everything below L3 is shared and audited.
3. Door E drops straight to the tool layer.

> **Narration.** Read the building top to bottom. Doors only differ at the top. Requests
> from A to D queue on Dragonfly streams, are routed by the agent, and reach data only
> through the tool layer. Door E skips the agent and lands on the same tool layer.

---

## Part 2 · The doors

### Sheet D-01 · Door A · browser chat

People sign in, lock their datasets, pick a mode and chat.

| Step | Action | Detail |
|---|---|---|
| 01 | Sign in | HTTP Basic · user or librarian role |
| 02 | Pick datasets | + opt in to shared memory |
| 03 | Choose mode | Chat-only · Manual · Assisted |
| 04 | Send prompt | `POST /message` → `request_id` |
| 05 | Poll result | survives reload via `sessionStorage` |

The reply comes back as one of three kinds:

| Reply | What the user sees |
|---|---|
| Cache reply | brain icon · Forget if yours |
| Tool reply | verbatim rows in results pane |
| SQL wizard | pick table & columns, resubmit |

**General notes**

1. Dataset choice and shared-memory opt-in lock for the session.
2. Only Chat-only answers are cached; tool modes always fetch fresh.
3. Regular users get `sql_query` only, even in tool mode.

> **Current behaviour.** Note 2 is narrower in the code. An Assisted turn that stays
> conversational also checks and stores the cache; only turns that use the tools skip it.
> Two kinds of reply are never cached: one that asks the user a question, and one that
> draws on the user's saved facts or preferences (answer path `chat_memory`). A cached
> reply shows the brain icon with "Answer not based on data". A `chat_memory` reply shows
> "Based on agent training and/or your saved notes, not a data query" instead.

> **Narration.** The browser door. Sign in, pick datasets once, choose a mode, send. The
> turn is queued and the page polls by `request_id`, so a reload never loses the answer.
> Replies come back as a cached answer, a tool answer with verbatim rows, or a wizard
> asking which table and columns to use.

### Sheet D-02 · Door B · data librarian

Curators shape how every other door routes and queries.

| Step | Action | Detail |
|---|---|---|
| 01 | Librarian sign-in | `role=librarian` · full toolbox |
| 02 | Describe datasets | topic text sharpens routing |
| 03 | Confirm queries | sample → `librarian_approved` |
| 04 | Seed knowledge | rules always on · facts per turn |
| 05 | Review & reset | decisions · shared memory · jobs |

Outcomes: **every door gets smarter** (better topic match, trusted query hints), and a
**write gate** keeps humans confirming writes.

**General notes**

1. A librarian-confirmed query is trusted on day one.
2. Knowledge added in the UI applies on the very next turn.
3. Un-sharing pulls an entry from the pool, not from its session.

> **Narration.** The librarian door is where curation happens. Dataset descriptions
> improve the topic gate, confirmed sample queries become trusted hints, and knowledge
> rules and facts ground every turn. The librarian also reviews the decision ledger,
> shared memory and scheduled jobs.

### Sheet D-03 · Door C · JSON API

Scripts and apps talk to the same agent with a bearer key.

| Step | Action | Detail |
|---|---|---|
| 01 | Mint key | `POST /api/key` with password |
| 02 | First request | datasets + `tool_mode` or `assisted` |
| 03 | Submit | `XADD session:<id>:requests` |
| 04 | Worker runs turn | `cg_agent` pool · 4 workers |
| 05 | Reply | `BLPOP` wait list · ≤ 600 s |

- **Rejected early:** 409 for a datasets change · 400 for both modes at once.
- **Three writes:** responses stream · wait list · result key.
- **Come back later:** `GET /result/<request_id>`.

**General notes**

1. The datasets list is required once, then fixed for the session.
2. Every reply, even a 504 or 502, carries the `request_id`.
3. Same memory, roles and gates as the browser door.

> **Narration.** The JSON API door. Mint a key once with your password. The first request
> sets the datasets and the mode. The turn is queued on a stream, a worker runs it, and
> the caller waits on a list. A timeout still returns the `request_id`, so the answer can
> be fetched later.

### Sheet D-04 · Door D · inbound MCP

Another agent consults DADS the way a person uses the chat.

| Step | Action | Detail |
|---|---|---|
| 01 | Connect | stdio · API key at startup |
| 02 | `list_datasets` | deterministic · no LLM |
| 03 | `describe_table` | real columns · ~0.1 s |
| 04 | `ask_guided` | table + columns pinned · or `ask` |
| 05 | Answer | `cg_mcp_agent` · own registry |

- **Direct path:** discovery tools need no stream and no model, and answer in under a second.
- **Out of scope?** A table outside the selection is refused.
- **Audit row:** `idx_audit` · `channel=inbound_mcp`.

**General notes**

1. The first `ask` or `ask_guided` call must pass datasets.
2. Guided mode removes guessing about tables and columns.
3. Read and consult only: no long-term memory is written.

> **Narration.** The inbound MCP door lets Claude Code, Claude Desktop or any MCP client
> consult DADS. Discovery tools run directly against Dragonfly with no model.
> `ask_guided` pins the table and columns so nothing is guessed. Answers run on their own
> consumer group and land in the same audit index.

### Sheet D-05 · Door E · direct MCP toolbox

Any MCP client calls the same tools the agent uses, with no agent in between.

| Step | Action | Detail |
|---|---|---|
| 01 | MCP client | LangGraph, IDE, any agent |
| 02 | Choose a tool | `ft_search` · `sql_query` · hybrid |
| 03 | Read-only gate | verb allowlist · writes held |
| 04 | Dragonfly search | `FT.SEARCH` / `FT.AGGREGATE` |
| 05 | Typed rows | same input, same output |

- **SQL → FT.\*:** SQL is translated, and joins are built as indexes.
- **Write?** `sql_write` and raw write verbs need a human.

**General notes**

1. This is the deterministic floor every other door stands on.
2. No prompt interpretation: the caller picks tool and arguments.
3. Joins are built as indexes, since Dragonfly has no native JOIN.

> **Narration.** Door E is the dfly-mcp toolbox itself. A client picks a tool and
> arguments directly: keyword, structured, vector and hybrid search, SQL translated to FT
> queries, joins built as indexes, Top-K. Read-only verbs run at once; anything that
> writes waits for a human.

---

## Part 3 · The user journey

### Sheet J-01 · Journey 1 · select data sets

Scope is chosen once, stored in Dragonfly and enforced on every call after.

**Live discovery** (`FT._LIST`, no registry: whatever indexes exist). The drawing shows
nine datasets found:

| Family | Datasets |
|---|---|
| takearide | rides · users · vehicles · promo_codes · user_promos · veh_locations · coinc_promos |
| music | reviews |
| zoo | revenue |

```mermaid
flowchart LR
    L["Live discovery<br/>FT._LIST"] --> S["Scope locked<br/>saved with shared_memory flag"]
    S --> O["Omit next time<br/>later calls inherit it"]
    S --> X["Change it → 409<br/>selection can't move"]
    S --> F["Off-list table<br/>refused before it runs"]
```

**General notes**

1. Browser: picker with a shared-memory checkbox. API and MCP: datasets on the first call.
2. Pass a list of names, or `all` for everything present at session start.
3. Fixing scope first keeps every later answer inside the chosen data.

> **Narration.** Step one of every journey. The service discovers indexes live; the user
> picks the ones this session may touch. That choice is locked in Dragonfly. Later calls
> inherit it, trying to change it gets a 409, and any tool call naming another table is
> refused.

### Sheet J-02 · Journey 2 · assess & route

Each turn is checked for a cached answer, a mode and a topic before any tool is touched.

```mermaid
flowchart TD
    P["Prompt<br/>any door A–D"] --> M{"Mode?"}
    M -- "Chat-only" --> H{"Cache hit?"}
    H -- hit --> SC["Serve cached<br/>no model call · Forget-able"]
    H -- miss --> AS["Answer & store<br/>new entry, shared=0"]
    M -- "Assisted" --> RW["Rewrite<br/>follow-up → standalone question"]
    RW --> OT{"On topic?<br/>cosine ≥ 0.30 or tag"}
    OT -- yes --> TL["Tool loop<br/>scoped tools → Sheet J-03"]
    OT -- no --> CV["Conversational<br/>history kept, no lookup"]
    M -- "Manual-Query" --> TL
```

**General notes**

1. Cache only serves Chat-only turns.
2. Assisted rewrites, then checks topic.
3. Off-topic stays a conversation.

> **Current behaviour.** Note 1 is narrower in the code. The *Conversational* branch
> under Assisted also checks the cache and stores its answer, the same as Chat-only. In
> Assisted mode, a reply answered without the tools gets a "Look it up" button, which
> re-sends the question straight to the tool loop and skips the topic check. See Sheet
> D-01 for the replies that are never cached.

> **Narration.** Step two. Chat-only turns check the semantic cache first. Manual-Query
> goes straight to the tool loop. Assisted rewrites a follow-up into a standalone
> question and checks it against the selected datasets' topics: on topic goes to tools,
> off topic stays conversational.

### Sheet J-03 · Journey 3 · deliver through tools

Every data call passes four inspections before Dragonfly runs it.

```mermaid
flowchart LR
    TC["Tool call<br/>model or caller proposes"] --> G1{"1 · Scope<br/>table in session datasets?"}
    G1 -- no --> R1["Refused<br/>names the session's datasets"]
    G1 --> G2{"2 · Role<br/>user: sql_query only"}
    G2 -- no --> R2["Not bound<br/>tool never offered"]
    G2 --> G3{"3 · Write<br/>read-only verb allowlist"}
    G3 -- no --> R3["Held<br/>human POSTs confirm_command"]
    G3 --> G4{"4 · Size<br/>≤ 1000 groups"}
    G4 -- no --> R4["Ask user<br/>reply yes, or narrow it"]
    G4 --> EX["Execute<br/>FT.SEARCH · FT.AGGREGATE"]
    EX --> OUT["Rows out<br/>+ tool log + idx_audit"]
```

| Gate | Check | If it fails |
|---|---|---|
| 1 · Scope | Is the table in the session's datasets? | Refused, naming the session's datasets |
| 2 · Role | Users get `sql_query` only | Not bound: the tool is never offered |
| 3 · Write | Read-only verb allowlist | Held until a human POSTs `confirm_command` |
| 4 · Size | ≤ 1000 groups | Ask the user: reply yes, or narrow it |

**General notes**

1. Gates run before the tool, so a blocked write can't be retried.
2. Only a human with the key can approve a held command.
3. Same question, same tool, same rows: the model never touches data.

> **Narration.** Step three. Whatever the door, a data call goes through the same four
> gates: scope, role, write and size. Each failure has a clear user-facing outcome. Only
> after all four does Dragonfly run the query, and the rows come back with a tool-log
> entry and an audit row.

---

## Part 4 · Under the floor

### Sheet M-01 · Mechanical core · streams

Doors A, C and D hand turns to Dragonfly streams instead of running them in the request.

```mermaid
flowchart LR
    DOOR["Door<br/>browser · API · inbound MCP"] --> RS["Request stream<br/>session:&lt;id&gt;:requests"]
    RS --> WP["Worker pool<br/>XREADGROUP · run · XACK"]
    WP --> RESP["Responses stream<br/>durable record"]
    WP --> WAIT["wait:&lt;request_id&gt;<br/>short-lived list"]
    WP --> RES["result:&lt;request_id&gt;<br/>re-readable key"]
    RESP --> AUD["Auditor<br/>cg_auditor"]
    WAIT --> CALLER["Caller<br/>BLPOP"]
    RES --> LATER["Later<br/>GET /result"]
```

**General notes**

1. Separate groups: `cg_agent` for web/API, `cg_mcp_agent` for MCP.
2. A failed turn stays pending instead of vanishing.
3. The auditor reads both registries without moving their cursors.

> **Narration.** The mechanical core. A door adds the prompt to the session's request
> stream. A worker reads it, runs the same turn handler, and acknowledges it. The answer
> is written three ways: a durable stream, a list the caller blocks on, and a key that
> can be read again later.

### Sheet M-02 · Trust loop · the tool layer learns

Query shapes that keep working become hints for the next similar question.

```mermaid
flowchart LR
    TC["Tool call<br/>scoped, gated, executed"] --> LOG["Log the shape<br/>idx_tool_log · 30-day TTL"]
    LOG --> DL["Decision ledger<br/>3 successes → confirmed"]
    DL --> HINT["Hint next time<br/>RRF hybrid search · own or curated"]
    HINT --> TC
    LIB["Librarian confirm<br/>instant: librarian_approved"] -- now --> DL
```

**General notes**

1. Failures only dent trust; they never create it.
2. Hints are scoped so one account's tables never leak to another.
3. A librarian approval is never downgraded by traffic.

> **Narration.** Every tool call is logged with a normalized shape. Three organic
> successes mark it confirmed; a librarian confirmation makes it approved immediately.
> The next similar question gets those shapes as hints, found by hybrid search scoped to
> the user's own or curated entries.

---

## Part 5 · Summary

### Sheet J-04 · The journey end to end

One request, traced across the five layers it touches.

```mermaid
flowchart LR
    subgraph USER
        U1["Datasets<br/>scope chosen"]
        U6["Answer<br/>+ request_id"]
    end
    subgraph DOOR
        D1["Lock & queue<br/>XADD request"]
    end
    subgraph AGENT
        A1["Assess<br/>cache · mode"]
    end
    subgraph TOOLS
        T1["Gate<br/>four checks"]
    end
    subgraph DRAGONFLY
        F1["Execute<br/>FT.SEARCH"]
    end
    U1 --> D1 --> A1 --> T1 --> F1 --> U6
```

Same path from doors A–D; door E joins at the tool lane.

> **Narration.** The whole journey on one sheet. The user picks datasets, the door locks
> them and queues the turn, the agent assesses it, the tool layer gates it, Dragonfly
> executes it, and the answer comes back with a `request_id` and an audit trail.

### Sheet S-01 · Door schedule

Every door locks scope first, and every answer leaves through the same gated tool layer.

| Mark | Door | Who | Auth | Modes / tools | Path |
|---|---|---|---|---|---|
| A | Browser chat | People | Password | Chat-only · Manual · Assisted | Streams → agent |
| B | Data librarian | Curators | Password · librarian | Describe · confirm · seed · review | Dashboard + agent |
| C | JSON API | Scripts, apps | Bearer key | `tool_mode` · `assisted` | Streams → agent |
| D | Inbound MCP | Other agents | Key at startup | `ask` · `ask_guided` · `describe_table` | MCP group → agent |
| E | Direct MCP | Any MCP client | Server config | `ft_search` · `sql_query` · hybrid … | Straight to tools |

> **Narration.** The door schedule, as on any set of drawings. Five doors, who uses each,
> how they authenticate, what modes or tools they offer, and the path their requests
> take. The constant across all five: scope is locked first and data only leaves through
> the gated tool layer.
