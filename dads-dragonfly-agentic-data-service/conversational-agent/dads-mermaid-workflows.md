# DADS request workflows

How a prompt travels through the harness, door by door. Traced from
`app.py`, `inbound_mcp.py`, `choreo.py`, `agent.py` and `auditor.py`.

## Corrected workflow description

The original five-step description:

> 1. prompt-submitted by caller 2. stream entry created 3. worker reads entry and passes as prompt to either a. LLM for chat response b. llm for tool-enhanced response c. tool for direct response 4. generated response is written to stream 5. worker retrieves response and delivers it to caller

The corrected version:

1. **The caller submits a prompt through a door.** Three doors use the stream:
   the browser chat page, the REST API, and the inbound MCP server's `ask` and
   `ask_guided` tools. Before anything is queued, the door checks auth and the
   session's locked dataset selection. It also folds mode flags into the
   prompt: `tool_mode` becomes the `#DFLY-TOOL-ON` sentinel, `assisted`
   becomes the assisted sentinel, and `ask_guided` appends the table and column
   constraint.
2. **The door writes the request to the session's own stream.** It first adds
   the session id to its door's registry set (`choreo:active_sessions` or
   `choreo:mcp_active_sessions`). Then it adds an entry to
   `session:{sid}:requests`. Every session has its own stream. There is no
   single shared queue.
3. **A worker in that door's consumer group claims the entry and runs one
   LangGraph turn.** `app.py` runs 4 workers in `cg_agent`, and
   `inbound_mcp.py` runs 1 in `cg_mcp_agent`. The turn first pulls memories
   and domain knowledge, then the `chat` node picks one of four routes, not
   three:
   - a. **Answer without calling the LLM:** a capability question, a
     memory-recall question, a semantic-cache hit, or the SQL table and column
     picker request.
   - b. **Plain LLM chat:** called on a cache miss. The answer is then stored
     in the semantic cache.
   - c. **LLM with tools:** the model calls Dragonfly tools for up to
     `DFLY_TOOL_MAX_ROUNDS` rounds.
   - d. **A tool runs first, then the LLM presents the result:** a verbatim
     `tool_name(args)` prompt, or a help-shaped prompt that forces the `help`
     tool. Inside the stream path, no tool result goes back to the caller
     without an LLM pass. Tool results that skip the LLM come only from the
     doors that bypass the stream (diagram 6).

   Every turn ends on one named **answer path** (table below), which the reply
   carries in `additional_kwargs["path"]`. `_run_tool_chat` returns it as the
   4th element of its tuple.
4. **The handler publishes the answer to three places.** Along with the reply,
   it publishes the answer path, tokens, tool refs, cache status and
   `started_at`, the time the worker picked the entry up. These go to an entry in
   the `session:{sid}:responses` stream (the durable record), a short-lived
   `wait:{request_id}` list for the blocked caller, and a
   `result:{request_id}` key for later lookups. The worker acks the request
   entry only if the handler succeeds. If the handler fails, the caller still
   gets an error answer, and the entry stays in the pending-entries list.
   Nothing retries it.
5. **The door, not the worker, delivers the answer.** The REST API and MCP
   doors wait on the `wait:` list with BLPOP, in slices of a few seconds. The
   browser door returns a `request_id` at once, and the page polls
   `GET .../result/{request_id}`, which reads the `result:` key. A REST caller
   whose connection dropped can read the same key through
   `GET .../api/chat/{sid}/result/{request_id}`.

Alongside all of this, `auditor.py` reads both streams through its own
`cg_auditor` group. It merges each request and response pair into an `audit:`
JSON document. Its reads don't move `cg_agent`'s cursor. The document indexes
the answer path and splits latency into `queue_ms` (submitted to picked up)
and `run_ms` (the turn itself). The librarian Usage Report groups calls by door
and by path from these documents.

## Answer paths

| Path | Graph | Meaning |
| --- | --- | --- |
| `cardinality_rerun` | both | The user approved a refused high-cardinality GROUP BY, and the question was rerun in the tool loop with the guard off. |
| `capability` | both | Canned capability text. No LLM call. |
| `memory_recall` | both | Answered from the memory store. |
| `picker` | web | Returned the table and column picker instead of an answer. |
| `picker_error` | web | The picker step failed: an unknown table, no matching columns, or no tables available. |
| `cache_hit` | both | Answered from the semantic cache. |
| `chat_llm` | both | Cache miss, then a plain LLM call. The answer is stored in the cache unless it asks the user a question. |
| `chat_memory` | both | Cache miss, then a plain LLM call whose answer repeats a word from one of the user's saved facts or preferences that the prompt didn't contain. Not cached; shown with a "Based on agent training and/or your saved notes, not a data query" note instead of the brain icon. |
| `nudge` | web | The LLM reply was replaced with the "click Assisted-Query-Mode" hint. |
| `tool_verbatim` | both | A typed `tool_name(args)` call ran directly, and the LLM presented the result. |
| `help_tool` | both | A help-shaped prompt forced the `help` tool, and the LLM presented the result. |
| `reset` | both | A help-shaped "start over" wiped the thread. Fixed text reply. |
| `rollback` | both | A help-shaped "go back" rolled back N checkpoints. Fixed text reply. |
| `scope_refusal` | both | A verbatim call named a table outside the session's datasets. |
| `confirm_required` | both | A gated write needs the `confirm_command` route before it runs. |
| `cardinality_ask` | both | The cardinality guard refused a GROUP BY, and the reply asks the user to approve it. |
| `tool_loop` | both | The tool loop produced an answer. |
| `tool_gave_up` | both | The tool loop stopped without an answer: repeated failures, a "which table?" question, a tool listing after a deflection, or a JSON call translated back to the user as text. |
| `tool_rounds_exhausted` | both | The tool loop used up `DFLY_TOOL_MAX_ROUNDS`. |

A turn whose handler raised has no path. Its `outcome` is `error`.

## 1. Overview: all doors

```mermaid
flowchart LR
    subgraph Doors
        B["Browser chat page<br/>POST /u/{uid}/chat/{sid}/message"]
        A["REST API<br/>POST /u/{uid}/api/chat/{sid}"]
        M["Inbound MCP<br/>ask / ask_guided"]
    end

    subgraph Dragonfly
        REG1[("SET choreo:active_sessions")]
        REG2[("SET choreo:mcp_active_sessions")]
        REQ[("STREAM session:{sid}:requests")]
        RESP[("STREAM session:{sid}:responses")]
        WAIT[("LIST session:{sid}:wait:{rid}")]
        RES[("STRING session:{sid}:result:{rid}")]
        AUD[("JSON audit:{rid}")]
    end

    subgraph APP["app.py process"]
        W1["4 workers<br/>group cg_agent<br/>handle_api_request"]
        AU["auditor<br/>group cg_auditor"]
    end

    subgraph MCPP["inbound_mcp.py process"]
        W2["1 worker<br/>group cg_mcp_agent<br/>handle_mcp_ask"]
    end

    B -- SADD --> REG1
    A -- SADD --> REG1
    M -- SADD --> REG2
    B -- XADD --> REQ
    A -- XADD --> REQ
    M -- XADD --> REQ

    REG1 -. SMEMBERS .-> W1
    REG2 -. SMEMBERS .-> W2
    REQ -- XREADGROUP --> W1
    REQ -- XREADGROUP --> W2

    W1 -- "XADD + RPUSH + SET" --> RESP & WAIT & RES
    W2 -- "XADD + RPUSH + SET" --> RESP & WAIT & RES

    WAIT -- BLPOP --> A
    WAIT -- BLPOP --> M
    RES -- "GET (polled)" --> B

    REQ -- XREADGROUP --> AU
    RESP -- XREADGROUP --> AU
    AU --> AUD
```

## 2. Browser chat door

The route returns as soon as the request is queued. The page then polls for
the answer, so a reload or a dropped connection loses nothing.

```mermaid
sequenceDiagram
    autonumber
    actor U as Browser
    participant R as app.py chat_message
    participant DF as Dragonfly
    participant W as cg_agent worker
    participant G as Web graph turn

    U->>R: POST /chat/{sid}/message {input, sql_wizard?}
    R->>R: Basic auth, session datasets must be set (else 409)
    R->>DF: SADD choreo:active_sessions sid
    R->>DF: XADD session:{sid}:requests (channel=browser)
    R-->>U: {request_id}
    loop until a reply is stored
        U->>R: GET /chat/{sid}/result/{request_id}
        R->>DF: GET session:{sid}:result:{request_id}
        R-->>U: {status: pending} or full reply
    end
    W->>DF: XREADGROUP cg_agent (all registered sessions)
    W->>G: handle_api_request then _handle_chat_turn
    G-->>W: reply, activity, path, cache, wizard, turn
    W->>DF: XADD responses, RPUSH wait list, SET result key (with path, started_at)
    W->>DF: XACK requests entry
    Note over U,R: A "wizard" reply opens the table and column picker. The page resubmits the same prompt with sql_wizard filled in.
```

## 3. REST API door

The route holds the HTTP request open and blocks on the reply list until the
answer arrives or `REQUEST_TIMEOUT_S` runs out.

```mermaid
sequenceDiagram
    autonumber
    actor C as API client
    participant R as app.py api_chat_message
    participant DF as Dragonfly
    participant W as cg_agent worker
    participant G as Web graph turn

    C->>R: POST /api/chat/{sid} Bearer key {input, tool_mode?, assisted?, datasets?}
    R->>R: validate, add sentinels, lock datasets on first call
    R->>DF: create session if new
    R->>DF: SADD choreo:active_sessions sid
    R->>DF: XADD session:{sid}:requests (channel=api)
    loop BLPOP slices under the socket timeout
        R->>DF: BLPOP session:{sid}:wait:{request_id}
    end
    W->>DF: XREADGROUP cg_agent
    W->>G: handle_api_request then _handle_chat_turn
    G-->>W: reply dict with outcome and path
    W->>DF: XADD responses, RPUSH wait list, SET result key (with path, started_at)
    W->>DF: XACK requests entry
    DF-->>R: popped reply
    R-->>C: {request_id, status, reply, wizard?, error?}
    alt timeout or lost connection
        R-->>C: 504 or 502 {request_id, status: pending}
        C->>R: GET /api/chat/{sid}/result/{request_id}
        R->>DF: GET session:{sid}:result:{request_id}
        R-->>C: reply, or status pending
    end
```

## 4. Inbound MCP door

A separate stdio process for one authenticated user. It has its own registry
and consumer group, so `app.py`'s workers never pick up its turns. Its worker
runs `agent.py`'s graph, not `app.py`'s.

```mermaid
sequenceDiagram
    autonumber
    actor X as External agent (Claude Code etc.)
    participant T as inbound_mcp.py ask / ask_guided
    participant DF as Dragonfly
    participant W as cg_mcp_agent worker (same process)
    participant G as agent.py build_graph turn

    X->>T: ask(message, session_id?, tool_mode?, datasets?)
    T->>T: lock datasets on first call
    Note over T: ask_guided appends the table and column constraint and forces tool_mode
    T->>DF: SADD choreo:mcp_active_sessions sid
    T->>DF: XADD session:{sid}:requests (channel=inbound_mcp, tool_mode)
    loop BLPOP slices
        T->>DF: BLPOP session:{sid}:wait:{request_id}
    end
    W->>DF: XREADGROUP cg_mcp_agent
    W->>G: handle_mcp_ask then _ask_impl
    G-->>W: reply text, path, tokens, tool refs, cache
    W->>DF: XADD responses, RPUSH wait list, SET result key (with path, started_at)
    W->>DF: XACK requests entry
    DF-->>T: popped reply
    T-->>X: reply text, error text, or timeout notice with request_id
```

## 5. Inside the worker: routing one turn

### 5a. Web graph (browser and REST API doors)

`app.py` `build_web_graph`: the `retrieve_memories` node, then the `chat` node.
Rounded end nodes name the answer path.

```mermaid
flowchart TD
    S([Request entry]) --> P["_invoke: strip sentinels into<br/>tool_mode and assisted flags"]
    P --> RM["retrieve_memories:<br/>user + session memories,<br/>domain facts for selected datasets"]
    RM --> OV{"Approval of a refused<br/>high-cardinality GROUP BY?"}
    OV -- yes --> P_RERUN(["cardinality_rerun<br/>rerun in the tool loop, guard off"])
    OV -- no --> CAP{"Capability question?"}
    CAP -- yes --> P_CAP(["capability<br/>canned text, no LLM"])
    CAP -- no --> MEM{"Memory recall question?"}
    MEM -- yes --> P_MEM(["memory_recall<br/>extract unsaved turns, answer from store"])
    MEM -- no --> AS{"Assisted mode?"}
    AS -- yes --> REW["LLM rewrites as<br/>standalone question"] --> LK{"About the selected data?"}
    LK -- yes --> TM["tool_mode = on"]
    LK -- no --> NUDGE
    AS -- no --> NUDGE["Tool Mode nudge checks<br/>(regex, semantic, on-topic)"]
    TM --> WZ
    NUDGE --> WZ{"Tool mode, not verbatim,<br/>not help-shaped?"}
    WZ -- "yes, picker answer supplied" --> VAL{"Table and columns valid?"}
    VAL -- yes --> CONSTRAIN["Add constraint to system prompt"] --> MODE
    VAL -- no --> P_PERR(["picker_error"])
    WZ -- "yes, no answer, no confident<br/>cached query shape" --> TABLES{"Tables available?"}
    TABLES -- yes --> P_PICK(["picker<br/>picker payload, not a stored turn"])
    TABLES -- no --> P_PERR
    WZ -- otherwise --> MODE{"tool_mode?"}
    MODE -- no --> NQ{"Nudge fired?"}
    NQ -- no --> CACHE{"Semantic cache hit?"}
    CACHE -- yes --> P_HIT(["cache_hit"])
    CACHE -- no --> USEMEM{"LLM call: does the reply<br/>use a saved memory?"}
    USEMEM -- no --> P_LLM(["chat_llm<br/>stored in cache unless<br/>it asks a question"])
    USEMEM -- yes --> P_CMEM(["chat_memory<br/>not cached"])
    NQ -- yes --> P_NUDGE(["nudge<br/>LLM call, reply replaced with<br/>'click Assisted-Query-Mode' hint"])
    MODE -- yes --> P_TOOLS(["path from _run_tool_chat<br/>(diagram 5c)"])
```

Every path then goes through `_handle_chat_turn`. It appends the turn to
history, bumps the turn counter, re-arms the idle consolidation job, maybe
starts memory extraction, and calls `publish_response`. A `picker` reply skips
all of that except `publish_response`, because it isn't a completed turn.

### 5b. agent.py graph (inbound MCP door)

A smaller `chat` node. It has no assisted mode, nudge, SQL picker, memory
extraction, or scheduler. `handle_mcp_ask` publishes whichever path it ends on.

```mermaid
flowchart TD
    S([Request entry]) --> RM["retrieve_memories"]
    RM --> OV{"Cardinality approval?"}
    OV -- yes --> P_RERUN(["cardinality_rerun"])
    OV -- no --> CAP{"Capability question?"}
    CAP -- yes --> P_CAP(["capability"])
    CAP -- no --> MEM{"Memory recall question?"}
    MEM -- yes --> P_MEM(["memory_recall<br/>formatted from memories"])
    MEM -- no --> MODE{"tool_mode?"}
    MODE -- no --> CACHE{"Cache hit?"}
    CACHE -- yes --> P_HIT(["cache_hit"])
    CACHE -- no --> USEMEM{"LLM call: does the reply<br/>use a saved memory?"}
    USEMEM -- no --> P_LLM(["chat_llm<br/>stored in cache unless<br/>it asks a question"])
    USEMEM -- yes --> P_CMEM(["chat_memory<br/>not cached"])
    MODE -- yes --> P_TOOLS(["path from _run_tool_chat<br/>(diagram 5c)"])
```

### 5c. Tool mode: `_run_tool_chat`

`agent.py`. Rounded end nodes are the path it returns as the 4th tuple element.
Every path that runs a tool ends in an LLM call, except the ones that stop to
refuse or to ask the user.

```mermaid
flowchart TD
    S([Tool-mode prompt]) --> V{"Prompt is a verbatim<br/>tool_name(args) call?"}
    V -- yes --> SC{"Outside session datasets?"}
    SC -- yes --> P_SCOPE(["scope_refusal"])
    SC -- no --> CONF{"Gated write:<br/>redis_command or sql_query?"}
    CONF -- yes --> P_CONF(["confirm_required<br/>confirm_command route runs it"])
    CONF -- no --> P_VERB(["tool_verbatim<br/>run the tool, LLM presents it"])
    V -- no --> H{"Help-shaped prompt?"}
    H -- rollback --> P_RB(["rollback"])
    H -- reset --> P_RS(["reset"])
    H -- "other, no confident<br/>cached query" --> P_HELP(["help_tool<br/>force help, LLM presents it"])
    H -- no --> LOOP["LLM with tools bound,<br/>SQL hints injected"]
    LOOP --> CALL{"Tool calls?"}
    CALL -- "no, plain answer" --> P_ANS(["tool_loop"])
    CALL -- "no, deflection or JSON<br/>call written as text" --> P_GIVE(["tool_gave_up"])
    CALL -- yes --> GATE{"Gated write?"}
    GATE -- yes --> P_CONF
    GATE -- no --> RUN["Run tools, log to toollog,<br/>feed results back"] --> GUARD{"Cardinality guard refused?"}
    GUARD -- yes --> P_CARD(["cardinality_ask"])
    GUARD -- no --> FAIL{"Too many failures?"}
    FAIL -- yes --> P_GIVE
    FAIL -- no --> DUP{"Same call repeated?"}
    DUP -- yes --> P_ANS
    DUP -- no --> ROUNDS{"Under DFLY_TOOL_MAX_ROUNDS?"}
    ROUNDS -- yes --> LOOP
    ROUNDS -- no --> P_EXH(["tool_rounds_exhausted"])
```

A repeated call forces one last LLM answer from what the loop already has, so
it ends on `tool_loop`. Too many failures ends on `tool_gave_up`, either with a
"which table?" question or a fixed failure message.

## 6. Paths that skip the stream

None of these write a request entry, get a worker, or create an audit record.
They are the only places a tool result reaches the caller without an LLM pass.
Instead, each call adds 1 to a per-day counter in the `ops_counts` hash
(`agent.count_op`), and the Usage Report lists those counts by door. The
`/librarian/*` routes and the CLI are not counted.

```mermaid
flowchart LR
    subgraph DIRECT["app.py routes (direct, in the request thread)"]
        TF["Tools Form<br/>POST /chat/{sid}/tools_call"] --> RAW["_call_tool_raw<br/>dataset scope + role check"]
        CC["POST /api/chat/{sid}/confirm_command"] --> RAW
        SH["POST /chat/{sid}/sql_help"] --> LLM1["LLM explains the SQL"]
        SUM["POST /chat/{sid}/summarize"] --> LLM2["LLM summarizes the session"]
        LIB["/librarian/* routes<br/>(also driven by librarian_cli.py)"] --> ADMIN["Admin reads and writes<br/>in Dragonfly"]
    end
    RAW --> MCPT["dfly_mcp tools"] --> DF[("Dragonfly")]
    ADMIN --> DF

    subgraph MCPD["inbound_mcp.py tools (direct)"]
        DT["describe_table"] --> DF
        SK["search_knowledge"] --> DF
        LD["list_datasets"] --> DF
        LDEC["list_decisions"] --> DF
    end

    subgraph CLIG["agent.py CLI"]
        CLI["You> prompt loop"] --> GR["build_graph ainvoke<br/>(same chat node as 5b)"] --> DF
    end
```
