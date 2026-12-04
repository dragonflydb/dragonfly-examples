# What's New, Bro — Grounding, Memory, Scheduling, Write Safety, and Tool Access

Straight talk on everything bolted onto the base agent since the last pass: a way to preload house rules and reference facts, a paper trail for which query shapes the agent actually trusts, a background job runner, a gate so the agent can't YOLO a write to Dragonfly, guided tools so an external agent can pin down a query before running it, and two ways for something other than a browser to talk to the agent (a JSON API and an MCP server). One section per feature: what it does, how it behaves day to day, and a quick example so you can see it, not just read about it.

---

## 1. Grounding knowledge base — teach the agent standing rules and facts

**What it is.** A place to put two kinds of text that used to live nowhere: hard rules the agent should always follow ("cite which tool gave you a number"), and background facts that only matter for certain questions ("here's what's in the zoo-revenue dataset"). Before this, the only way to steer behavior was editing the system prompt in code. Not anymore.

**How it behaves.** Rules get stitched into a block and added to every system prompt, so they're always in effect and don't change turn to turn, meaning they don't defeat whatever prompt caching the model server does. Facts are searched fresh on every turn (only when something matches; a weak match gets thrown out) and get attached to your message instead, right next to the memory recall block, not in the system prompt. Content comes from two places: `.md` files shipped with the app (`knowledge/builtin/`) and anything a librarian adds through the UI.

**How to use it.**

Ship a rule or fact by dropping a file under `knowledge/builtin/<domain>/`:

```markdown
# House voice
kind: rule
domain: tone

Name the tool that produced each number you state. Say "numeric_aggregate
returned 4312 rides", not "there are 4312 rides".
```

Then load it into the store:

```bash
python seed_knowledge.py -U redis://localhost:6379
```

Or skip the file and just add one from the Data Librarian page; there's a "Knowledge Base" card with a title/domain/kind/text form. No redeploy needed either way. A rule you add there shows up on the very next turn.

---

## 2. Decision ledger — a paper trail for which queries the agent trusts

**What it is.** The agent already had an informal way of noticing "this SQL shape has worked three times, I should prefer it"; it just had no visible record. Now every time that happens, it writes an actual entry: which tool, which query shape, how many times it's succeeded, how many times it's since failed. A librarian manually confirming a query counts too, immediately, no waiting for three successes.

**How it behaves.** This doesn't change how the agent picks tools mid-conversation; that logic was already there. It just makes the signal visible and permanent instead of buried in a log that ages out after 30 days. A librarian-confirmed entry is treated as more authoritative than an organically-earned one and won't get overwritten by ordinary traffic.

**How to use it.** Nothing to configure; it just accumulates. Go look at it on the Data Librarian page under "Decisions": tool, shape, status, confirmation/correction counts, when it was last confirmed. Click "Reset" on a row if a pattern turns out to be wrong. If it's still genuinely working, it'll just re-earn its spot the next time it succeeds.

---

## 3. Background scheduler — the agent can now do things without you asking

**What it is.** A small job queue running inside the web app. Right now it does exactly one thing: if you close a chat tab without hitting "End Session," your last few turns of facts used to just vanish, nothing was watching for an abandoned conversation. Now, 30 minutes after your last message, a background job quietly extracts whatever was left over.

**How it behaves.** Every message you send resets that 30-minute timer, so it only actually fires once a session goes properly quiet. If you do click "End Session," the timer gets cancelled since the work's already done. Every job's start and finish gets written to a local log file (`scheduler_jobs.log`, one JSON line per event: job id, timestamp, status) so you can tail it and watch the scheduler actually doing something, independent of digging through Dragonfly.

**How to use it.** Nothing to do; it's automatic. If you're curious what's queued or want to check on stuck jobs, there's a "Scheduled Jobs" card on the Data Librarian page, or just:

```bash
tail -f scheduler_jobs.log
# {"job_id": "idle_consolidate:owen:abc123", "ts": 1789..., "status": "started"}
# {"job_id": "idle_consolidate:owen:abc123", "ts": 1789..., "status": "completed"}
```

---

## 4. API keys + JSON chat API — talk to the agent from code

**What it is.** Up to now the only way in was the browser (HTTP Basic auth, one prompt per user). Now any account can mint an API key and hit a JSON endpoint instead. Same agent, same memory, same role-based tool restrictions, just no browser required.

**How it behaves.** One live key per account; generating a new one kills the old one. Minting/rotating/revoking a key requires your password, not the key itself, so a leaked key can't be used to issue itself a replacement. A `session_id` you make up gets auto-registered on first use; no separate "create session" call. Everything that happens on a normal turn (memory extraction, the idle timer from #3, turn counting) happens here too, identically. The reply also echoes your original input back alongside the answer, so a caller doesn't have to track what it sent.

**How to use it.**

Mint a key (from the "API Access" card on your own session page, or):

```bash
curl -u owen:mypassword -X POST http://localhost:8080/u/owen/api/key
# {"api_key": "AbCdEf123..."}
```

Then talk to it:

```bash
curl -X POST http://localhost:8080/u/owen/api/chat/my-session-1 \
  -H "Authorization: Bearer AbCdEf123..." \
  -H "Content-Type: application/json" \
  -d '{"input": "how many rows are in the reviews dataset?", "tool_mode": true,
       "datasets": ["idx_musicequipment_reviews"]}'
```

`tool_mode: true` is the API's version of selecting "Manual-Query-Mode" in the browser; it lets the agent actually query Dragonfly instead of answering from context alone.

`"assisted": true` (`api_client_demo.py --assisted-mode`) is the alternative to `tool_mode` (the browser's "Assisted-Query-Mode"): the caller just converses, and each turn the agent rewrites the message as a standalone question and looks it up only if it's about the session's datasets, keeping the conversation history either way. A reply that did a lookup carries `lookup_question`. Sending both `tool_mode` and `assisted` is a `400`.

`datasets` sets which datasets this session may query: a list of dataset names, or `"all"`
for every dataset that exists when the session starts. It is required on a session's first
request (without it the reply is a `409`) and fixed from then on, so later requests can leave
it out. Sending a different list later also gets a `409`.

---

## 5. Write confirmation gate — the agent can't YOLO a write to Dragonfly

**What it is.** `redis_command` used to run whatever verb the model decided to run. Now anything that isn't on a fixed read-only allowlist (`GET`, `HGETALL`, `SCAN`, `FT.SEARCH`, and the like) gets stopped cold, before it ever touches Dragonfly, and handed back to you as a confirmation message instead of a result.

**How it behaves.** This is checked up front, not inside the tool itself: FastMCP turns a tool-raised exception into plain text, so a check buried inside `redis_command` couldn't reliably stop the model from treating a blocked write as just another retryable failure. Only a human can finish the job, by POSTing the exact same command back to a dedicated confirm route; the model has no path to that route itself, so this is a real gate on the model's choices, not a flag it could flip on its own.

**How to use it.** Nothing to set up. If the agent tries a write or an unrecognized verb, you'll see something like this in the chat:

```
'SET foo bar' was not run. redis_command needs a human to confirm it first,
outside this chat -- POST /u/<user_id>/api/chat/<session_id>/confirm_command
with {"command": "SET", "args": ["foo", "bar"]}.
```

Confirm it for real:

```bash
curl -X POST http://localhost:8080/u/owen/api/chat/my-session-1/confirm_command \
  -H "Authorization: Bearer AbCdEf123..." \
  -H "Content-Type: application/json" \
  -d '{"command": "SET", "args": ["foo", "bar"]}'
```

Role restrictions still apply on this route too, so confirming doesn't bypass anything #4's role gating already blocks.

---

## 6. Guided-query MCP tools — pin the table down before you ask

**What it is.** Two new tools on the inbound MCP server from #7 below: `describe_table` and `ask_guided`. Same idea as the web UI's SQL wizard, where a human picks a table and its columns before a query runs, now available to any external agent talking over MCP.

**How it behaves.** Plain `ask(tool_mode=True)` still works solo and is still the fastest path; the agent picks the table and columns itself, possibly reusing a decision-ledger-confirmed shape from #2. Guided mode is the deliberate alternative: call `list_datasets` to see what's available, `describe_table(table)` to get that table's real column names straight from Dragonfly (no LLM involved), then `ask_guided(message, table, columns)` to ask your question locked to exactly that table and those columns, no guessing allowed. A session's first `ask` or `ask_guided` call must also pass `datasets` (a list of names from `list_datasets`, or `"all"`); the session can only query those from then on, and `ask_guided` refuses a table outside them.

**How to use it.** From any MCP client already wired up per #7:

```
list_datasets()
describe_table("idx_zoo_revenue")
# ["item", "quantity", "revenue", "timestamp"]
ask_guided("what's total revenue by item?", table="idx_zoo_revenue",
           columns=["item", "revenue"])
```

Reach for guided when you already know the table you want, or you want the query's shape nailed down instead of left to the model to figure out.

---

## 7. Inbound MCP server — let an AI agent use DragonFlyris as a tool

**What it is.** Same idea as #4, but for another AI agent instead of a script: Claude Code, Claude Desktop, or anything else that speaks MCP can connect to DragonFlyris directly and use it, the same way those tools already let you plug in other MCP servers. This is a brand-new, separate server (`inbound_mcp.py`), not the same one the agent itself uses internally to query Dragonfly.

**How it behaves.** It authenticates once at startup with an API key (same keys as #4) and then exposes tools for the rest of that connection's life: `ask` (a real conversation, freestyle), `ask_guided` and `describe_table` (the pinned-down workflow from #6), `search_knowledge`, `list_datasets`, `list_decisions` (librarian accounts only). One thing it does *not* do: it doesn't run memory extraction, so nothing asked through it gets mined into your long-term memory the way a browser or API conversation does. It's read/consult access, not a third place your facts get written from.

**How to use it.** Add it to your MCP client's config as a command to launch, with the identity passed via environment variables:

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

Once connected, the other agent can just ask it things: *"use dragonflyris to check what's in idx_zoo_revenue"* calls `list_datasets` or `ask` under the hood and gets back a real answer grounded in this app's actual memory and knowledge base, not a guess.

---

## The tool access framework, in one picture

Four doors lead to the same agent, and they all answer to the same rules:

1. **The browser**, in Manual-Query-Mode or Assisted-Query-Mode, HTTP Basic auth, one session per tab.
2. **The JSON API** (#4), a bearer token swapped for the browser prompt, `tool_mode: true` (or `assisted: true`) doing the same job as the mode buttons.
3. **The inbound MCP server** (#7), for another agent instead of a human, freestyle (`ask`) or pinned down first (`ask_guided`, #6).
4. **The Tools Form / verbatim calls** in the web UI, for typing a tool call directly.

Whichever door you come through, two gates stay in effect every time. Role decides the tool list up front: a regular account gets `sql_query` only in tool mode, a librarian account gets the full set, including `redis_command` and the decision-ledger tools; that check happens before a single tool runs, not as an afterthought. And `redis_command` itself has its own second gate (#5): read-only verbs run immediately regardless of role, anything else stops and waits for a human to confirm it through a route the model can't reach on its own. Same agent, same memory, same rules, no matter which door you walked in.
