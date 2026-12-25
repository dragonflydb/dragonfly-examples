# DADS: Dragonfly Agentic Data Service

A context management framework for LLM agents built on Dragonfly: semantic caching,
memory management, and deterministic data retrieval through MCP tooling, behind five doors
(browser chat, data librarian dashboard, JSON API, inbound MCP, and the direct `dfly-mcp`
toolbox). `DADS_BLUEPRINT.md` walks through the doors and the request journey.

This folder is a snapshot of the dragonfly-harness project at commit `4844c08`. Unlike the
rest of this repository, it is licensed under the Apache License 2.0; see [`LICENSE`](LICENSE).

![DADS starting premise](./images/DADS_StartingPremise.png)
![Slide1](./images/slide1.png)
![Slide2](./images/slide2.png)
![Slide3](./images/slide3.png)
![Slide4](./images/slide4.png)
![Slide5](./images/slide5.png)
![Slide6](./images/slide6.png)
![Slide7](./images/slide7.png)
![Slide8](./images/slide8.png)
![Slide8a](./images/slide8a_DADS_Overview_bullets.png)
![Slide9](./images/slide9.png)

**The dragon's hoard:** an animated map of the data DADS keeps in Dragonfly, drawn as concentric rings guarded by a coiled dragon. The rings hold security, audit and provenance, metadata and knowledge, and agent streams and job queues, around a golden core of business data. Click a ring to see its key patterns and data structures. GitHub shows only the source of [`DADS_Data_Layers_Fun/dragons-hoard.html`](./DADS_Data_Layers_Fun/dragons-hoard.html), so download the file and open it in a browser to see the animation.

## Patterns implemented

* **Semantic caching:** a vector search over earlier prompt/response pairs. A close enough match is returned without calling the LLM. Owners can forget an entry. See the brain icon notes below.
* **Three-layer memory:** the semantic cache, a per-session LangGraph checkpointer, and long-term facts extracted from the conversation and recalled with hybrid search. See `conversational-agent/memory-guide.md`.
* **Shared Memory (opt-in):** sessions can share cached answers with each other. See below.
* **Async prompt submission over Dragonfly streams:** browser, API and MCP turns are queued, run by a worker pool, and can be fetched again by `request_id`. See below.
* **Dataset selection:** each session is locked to the datasets it picks, and tool calls and dataset facts stay inside that scope.
* **Three query modes:** Chat-Only, Manual-Query (MCP tools against Dragonfly Search), and Assisted (the agent decides each turn whether to look the answer up).
* **Auditing:** a separate consumer group folds each request/response pair into one searchable JSON document (`auditor.py`).
* **Background scheduling:** idle sessions are consolidated into long-term memory by `scheduler.py`.

### Async submission and handling of prompts

Browser chat, the JSON API (`POST /u/<user_id>/api/chat/<session_id>`) and the inbound MCP `ask` tool don't run the turn in the request thread. They hand it off through Dragonfly (`conversational-agent/choreo.py`):

1. **Submit.** The door adds the session to a registry SET (`choreo:active_sessions`, or `choreo:mcp_active_sessions` for MCP). It then `XADD`s the prompt onto that session's own request stream, `session:<id>:requests`, under a new `request_id`.
2. **Work.** A pool of workers in one consumer group (`cg_agent`, 4 workers by default, `API_WORKER_COUNT`) reads the registry to find active sessions and `XREADGROUP`s their request streams. A worker runs the same turn handler the browser uses, then `XACK`s the entry. If the handler fails, the entry stays in the pending-entries list.
3. **Publish.** The answer goes to three places, all written by the one worker:
   * `session:<id>:responses`: an append-only stream, the durable record.
   * `session:<id>:wait:<request_id>`: a short-lived list the waiting caller `BLPOP`s, so it doesn't have to poll.
   * `session:<id>:result:<request_id>`: a plain key that the `BLPOP` can't consume, so the answer can be read again.
4. **Wait or come back later.** The caller blocks for up to `REQUEST_TIMEOUT_S` (600s), using `BLPOP` in slices that stay under the client socket timeout. Every reply, including a timeout (`504`) or a lost connection (`502`), carries the `request_id`. To fetch the answer later, call `GET /u/<user_id>/api/chat/<session_id>/result/<request_id>`. It returns the same fields, or `"status": "pending"` if no answer is stored yet. Results expire after the wait window.

`auditor.py` reads the same streams in its own consumer group (`cg_auditor`) and doesn't move the agent group's cursor. Not yet built: reclaiming stuck pending entries (XAUTOCLAIM) and dead-lettering.

Browser chat takes the same path. `POST /u/<user_id>/chat/<session_id>/message` returns a `request_id` immediately, and the page polls `GET /u/<user_id>/chat/<session_id>/result/<request_id>` (password-authenticated, same fields) until the reply lands. The page keeps the pending `request_id` in `sessionStorage`, so after a dropped connection or a page reload it picks up the wait where it left off instead of losing the answer or prompting a resend.

### Shared Memory options

The semantic cache is private by default: a lookup matches only entries from the same user and session. Shared Memory widens that, but only when a session opts in:

* **Opt-in per session, locked when chosen.** In the WebUI, the dataset picker has a "Make this part of shared memory" checkbox. Through the API, send `"shared_memory": true` together with `"datasets"` on the session's first request. The choice is saved in Dragonfly with the dataset selection and can't change for the rest of the session.
* **What an opted-in session reads.** Its own entries, plus any entry another session has explicitly shared, whatever datasets either session selected. A session that hasn't opted in never sees shared entries.
* **Why no dataset scoping is needed.** Only Chat-Only answers are ever cached. Manual-Query and Assisted lookups skip the cache, so no shared entry holds data pulled from a dataset.
* **How an entry gets shared.** Every new cache entry starts with `shared=0`. In an opted-in session, each reply that this session stored, or that came from one of its own cache entries, shows an "Add to shared memory" checkbox. Ticking it sets `shared=1` on that entry. The server checks that the entry belongs to this user and session, so you can't share someone else's private entry. An answer served from another user's shared entry is labeled "Answered from shared memory (cached by another user)" and has no Forget button.
* **Data librarian curation.** The Librarian page (`/librarian`) has a Shared Memory section listing every shared entry. A librarian can edit a shared response to correct it, or un-share it. Un-sharing takes the entry out of the pool, and it stays intact in its original session.
* **Not shared:** tool-mode answers (never cached), long-term facts, and session history.

## NB: several of the skills anticipate data from a demo DB created when you run any instance of CockroachDB. (CRDB)
## instructions for the installation and running of a single instance of CDRB and then running a Change Data Capture client are found in this other repo:

![FunWithDragonFly](https://github.com/owentechnologist/FunWithDragonflyDB/blob/main/README.md)

<details><summary>additional instructions for testing more tables/entities/queries :
:</summary>
<p>

```

## dragonfly Search Setup: 

FT.CREATE idx_takearide_vehicles ON JSON PREFIX 1 takearide:vehicle: SCHEMA
  $.id AS VEHICLE_ID TEXT
  $.city AS CURRENT_CITY TAG
  $.current_location AS STREET_ADDRESS TEXT
  $.status AS CURRENT_STATUS TAG
  $.type AS VEHICLE_TYPE TAG
  $.ext.color AS COLOR TAG
  $.ext.brand AS BRAND TAG
  $.creation_time AS CREATION_TIME NUMERIC SORTABLE

FT.CREATE idx_takearide_vehicle_location_histories ON JSON PREFIX 1 takearide:vehicle_location_history: SCHEMA
  $.city AS CITY TAG
  $.ride_id AS RIDE_ID TEXT
  $.timestamp AS TIMESTAMP NUMERIC SORTABLE
  $.geo AS GEO GEO

FT.CREATE idx_takearide_users ON JSON PREFIX 1 takearide:user: SCHEMA
  $.city AS CITY TAG
  $.id AS USER_ID TEXT
  $.name AS NAME TEXT
  $.address AS ADDRESS TEXT
  $.credit_card AS CREDIT_CARD NUMERIC SORTABLE

FT.CREATE idx_takearide_user_promo_codes ON JSON PREFIX 1 takearide:user_promo_code: SCHEMA
  $.city AS CITY TAG
  $.user_id AS USER_ID TEXT
  $.code AS PROMO_CODE TEXT
  $.usage_count AS USAGE_COUNT NUMERIC
  $.timestamp AS TIMESTAMP NUMERIC SORTABLE

FT.CREATE idx_takearide_rides ON JSON PREFIX 1 takearide:ride: SCHEMA
  $.city AS CITY TAG
  $.vehicle_city AS VEHICLE_CITY TAG
  $.rider_id AS RIDER_ID TEXT
  $.vehicle_id AS VEHICLE_ID TAG
  $.start_address AS START_ADDRESS TEXT
  $.end_address AS END_ADDRESS TEXT
  $.start_time AS START_TIME NUMERIC SORTABLE
  $.end_time AS END_TIME NUMERIC SORTABLE
  $.revenue AS REVENUE NUMERIC SORTABLE

FT.CREATE idx_takearide_promo_codes ON JSON PREFIX 1 takearide:promo_code: SCHEMA
  $.code AS CODE TEXT
  $.description AS DESCRIPTION TEXT
  $.creation_time AS CREATION_TIME NUMERIC SORTABLE
  $.expiration_time AS EXPIRATION_TIME NUMERIC SORTABLE
  $.rules.type AS RULE_TYPE TAG
  $.rules.value AS RULE_VALUE TEXT


FT.CREATE idx_takearide_coincidental_promo_code_by_user ON JSON PREFIX 2 takearide:promo_code: takearide:user_promo_code: SCHEMA
  $.code AS PROMO_CODE TEXT
  $.rules.type AS RULE_TYPE TAG
  $.rules.value AS RULE_VALUE TEXT
  $.expiration_time AS EXPIRATION_TIME NUMERIC SORTABLE
  $.city AS CITY TAG
  $.user_id AS USER_ID TEXT
  $.usage_count AS USAGE_COUNT NUMERIC
  $.timestamp AS TIMESTAMP NUMERIC SORTABLE



## CockroachDB SQL STUFF:

SELECT job_id, full_table_names, status FROM [SHOW CHANGEFEED JOBS]; 

CREATE CHANGEFEED FOR TABLE movr.promo_codes INTO 'webhook-https://localhost:3000?insecure_tls_skip_verify=true' WITH updated;
CREATE CHANGEFEED FOR TABLE movr.rides INTO 'webhook-https://localhost:3000?insecure_tls_skip_verify=true' WITH updated;
CREATE CHANGEFEED FOR TABLE movr.user_promo_codes INTO 'webhook-https://localhost:3000?insecure_tls_skip_verify=true' WITH updated;
CREATE CHANGEFEED FOR TABLE movr.users INTO 'webhook-https://localhost:3000?insecure_tls_skip_verify=true' WITH updated;
CREATE CHANGEFEED FOR TABLE movr.vehicle_location_histories INTO 'webhook-https://localhost:3000?insecure_tls_skip_verify=true' WITH updated;

```

</p>
</details>


## the skills built so far are found in the mcp subdirectory and they are imported as part of the agentic framework when you start the app

## the agent can be wired as you please - I do dev on my macbook and use vllm Server as it supports multiple parallel task execution for the models it hosts.
## install vllm server using uv:

### Using a different, possibly remote LLM instead of the local vllm server

Every LLM client in this project (the web app, the CLI, inbound_mcp.py) is built from the same
settings, all overridable by env var instead of code changes:

```
export LLM_BASE_URL=https://api.your-provider.com/v1   # any OpenAI-compatible endpoint
export LLM_MODEL=the-model-name-that-provider-expects
export LLM_API_KEY=sk-...                               # real bearer token; local vllm-mlx ignores it
export LLM_EXTRA_BODY_TUNING=false                      # see below
```

Skip `./vllm_launch_with_app.sh` entirely in that case -- there's no local server to start.

`LLM_EXTRA_BODY_TUNING` defaults to `true`, matching this project's own local vllm-mlx setup: it
forces `max_tokens`/`repetition_penalty` through `extra_body`, a workaround this specific
`langchain-openai` version needs for vllm-mlx specifically (see `settings.build_llm_kwargs`'s own
comment for exactly why). Most hosted/remote providers want the opposite -- `repetition_penalty`
isn't a standard field, and a strict API can reject the whole request for sending an unrecognized
one -- so set it to `false` for anything other than vllm-mlx.

### SETUP:
* CD to the conversational-agent sub-directory:

```
cd conversational-agent
```

* Install uv and create a virtual environment:

```

uv venv venv --python 3.12 --seed
source venv/bin/activate
export VLLM_TARGET_DEVICE=empty
uv tool install vllm-mlx
uv pip install -r requirements.txt

```

* to launch the local vllm server use the vllm_launch_with_app.sh file in the conversational-agent subdirectory

```
./vllm_launch_with_app.sh
```

* there are a bunch of settings in the settings.py file (most are easily overriden by exporting settings in the current shell environment and/or editing the launch.sh file)
* Launch the webapp and agentic & caching framework: (the cmdline args point the webapp at the target Dragonfly instance). 

* if using TLS (for a cloud instance for example)
```
export DRAGONFLY_USE_TLS=True
```

* then start the application in a separate shell from the one that started vllm-mlx: 

#### from the conversational agent directory:

```
source venv/bin/activate
```

#### start the webapp and agent service:
```
./launch.sh -H localhost -p 6379 -s yourpassword
```

## A webUI will be hosted local to the app instance and accessible on port 9026 (unless you change that port in the launch.sh or elsewhere)


![Opening Screen](./images/openingScreen.png)

## The opening screen allows you to create a user and launch a session for that user:

![Select a Session](./images/selectASession.png)


## once in a session you will be able to chat with your agent. 

![Chat-Only mode](./images/Chat-Only-Mode.png)

## Your facts and preferences will be remembered as you chat and if you leave and later return to a session, the agent will load data points from dragonfly specific to your session to maintain continuity.

## if, while in a regular chat, you find yourself repeating a similar question/response, you will experience semantic caching where the agent will use vector search to locate a similar prompt and return you the saved response rather than calculating a new one.

In the WebUI, a reply that came from the semantic cache, or was just saved to it, shows a brain icon (🧠) underneath. If you own that cached answer, a 'Forget' button beside the icon deletes it, so the next similar question gets a fresh answer. A cached answer shared by another user shows the icon without the button. JSON API replies carry the same information in a `cache` field: `{"entry_id", "status": "hit" | "stored", "forgettable"}`.

## The brain Icon shows non-deterministic results while a link to a query (which appears under every deterministic data query response) guarantees you are seeing live data from your Dragonfly data source.  You can nudge the Assisted-Query-Mode to call a tool and query the data by clicking the magnifying glass 'Look it up' option that appears under a response.


![Transition to Assisted-Query mode](./images/transition-to-assisted-query.png)

## The Assisted Query mode will distinguish between responses that come from the Agent memory or training or creativity vs deterministic query results. 

![Assisted-Query mode](./images/Assisted-Query-mode.png)

## there is a tool mode which does *not* allow for semantic caching of user questions, because it is assumed that in tool mode users will always want 'fresh' data.  Tool mode utilizes the mcp tools and loads them dynamically as needed and triggered by selecting the 'Manual-Query-Mode' radio button at the bottom left of the WebUI. 

## 'Manual-Query-Mode' is selected, user prompts will be interpreted for the most part as requests for data from dragonfly and the LLM will endeavor to call the correct tool as necessary to answer data-related questions using Dragonfly search.  The Agent will ask for confirmation of 'table and column' from the user and play dumber than it does when in Assisted-Query-Mode.

## Assisted mode (the WebUI's 'Assisted-Query-Mode', or API callers): converse normally and let the agent decide, turn by turn, whether to look the answer up.

With assisted mode on, nobody switches to Manual-Query-Mode. On each turn the agent rewrites your message as a standalone question, so a follow-up like "and how many of those are 5 stars?" keeps its context. If that question is about the session's selected datasets, the agent answers it with the tools. Otherwise it answers conversationally. The conversation history is kept either way. In the browser, select 'Assisted-Query-Mode'; through the API, send `"assisted": true` in the JSON body instead of `"tool_mode": true` (sending both is a `400`). When the agent did a lookup, the reply includes `lookup_question`: the standalone question it looked up. `ASSISTED_HISTORY_MESSAGES` (default `6`) sets how many earlier messages the rewrite reads.

Try it from the conversational-agent directory with the demo client's `--assisted-mode` flag:

```
uv run api_client_demo.py --session demo-2 --assisted-mode "which instrument has the most reviews?"
uv run api_client_demo.py --session demo-2 --assisted-mode "and how many of those are 5 stars?"
```

## The WebUI beyond the chat window

Two side panes sit to the right of the chat. Both are collapsed by default; click ◀ to open one.

![Busy session with the side panes open](./images/busysession-owen.png)

1. **Memory & LLM Activity:** a log of each turn's memory lookups, cache checks, LLM calls and tool calls.
2. **Results:** the raw output of tools you call directly with the **Tools Form** button next to the chat box. Pick a tool and fill in its inputs (target indexes, field names, and values to use). These calls never go through the LLM and are never saved to memory, history, or facts. Drag the pane's left edge to resize it.

Next to **Tools Form**, the **SQL Tool** button opens a dialog that runs a SQL query directly and shows its most recent result. Its **Get Help** button asks the LLM about that query. Both buttons are available in Assisted-Query-Mode and Manual-Query-Mode.

### Additional data can be loaded that contains reviews of musical instruments and accessories:

#### Assuming you are in the conversational-agent directory and have done: 'source venv/bin/activate'

* load the data from a file:

```
uv run ../load_reviews.py
```

* create embeddings for the text elements to enable vector search:

```
uv run ../add_embeddings.py
```

* Add a search index:

```
uv run ../build_search_index.py
```

### Additional data can be loaded that contains revenue numbers for a zoo:

* The script to create this zoo data is found here:

![jupyter-workbook](https://github.com/owentechnologist/dfJupyterBookWorkshop)
 
* Establish the workbook's connection to your target Dragonfly Instance (this is accomplished in the first cell of dflyLab.ipynb and will require you to either hard code a URL and credentials or create private_connections.py in your copy of the project as described in the first cell.) 

* Search for "DFLY_ZOO_REVENUE" in dflyLab.ipynb and execute the cells that follow after that label (they begin with DFLY_REVENUE_STEP_1, and go to DFLY_REVENUE_STEP_5)

#### The orders are added as stream events, then converted into Hashes which are indexed by Dragonfly.  This indexed data works well with the example tool: zoo_revenue_totals_by_item 




## License

Copyright 2026 DragonflyDB, Ltd. Licensed under the [Apache License, Version 2.0](LICENSE).

The dataset files in `data/` and third-party dependencies are not covered by this license; they remain subject to their own terms.
