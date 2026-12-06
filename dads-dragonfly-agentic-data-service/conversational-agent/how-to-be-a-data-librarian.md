# How to Be a Data Librarian — No Browser Required

Everything on the Data Librarian page — datasets, the knowledge base, curated SQL
samples, the decision ledger, scheduler jobs, session admin, the shared-cache pool, the
usage report, and approving a gated write — is a plain HTTP route behind Basic Auth.
`librarian_cli.py` wraps all of it so you can do librarian work from a terminal or a script instead of clicking around. One command per
action, JSON in, JSON out.

> Every flag below matches the route it calls as of this writing. Code drifts — if a flag
> looks stale, `python librarian_cli.py <resource> --help` beats trust.

---

## 0. Setup

```bash
cd conversational-agent
python librarian_cli.py --help
```

The connection flags `--base-url` (default `http://localhost:8080`), `--librarian-user`
(default `datalibrarian`), and `--librarian-password` go **before** the resource, not after
it: `librarian_cli.py --base-url <url> knowledge list` works, while
`librarian_cli.py knowledge list --base-url <url>` fails with "unrecognized arguments".
Every example below without them is talking to the default local instance. The password
defaults to the seeded placeholder (`dlpass26`) — fine for a fresh dev box, wrong for
anything real. If this
deployment has rotated it, pass the real one every time:

```bash
export LIBRARIAN_ARGS="--base-url https://your-host --librarian-password <real password>"
python librarian_cli.py $LIBRARIAN_ARGS datasets list
```

(There's no env-var auto-pickup in the script on purpose — keeping auth explicit on the
command line, or in a shell var you control, beats a silent default. Rotating the password
itself still has to happen through `set_password`/the UI, same as always — see
`care-and-feeding.md` §2 for why the env var alone won't do it.)

---

## 1. Datasets — fix up how a dataset introduces itself

**What it is.** The one-line description attached to a live search index, shown to the
model when it's deciding which dataset answers a question.

```bash
python librarian_cli.py datasets list

python librarian_cli.py datasets describe idx_zoo_revenue \
  "Daily per-exhibit ticket and concession revenue, one row per exhibit per day."
```

---

## 2. Curated SQL samples — turn a good query into a trusted shortcut

**What it is.** The fast-track for the decision ledger: instead of waiting for a query
shape to earn trust organically (three successes), a librarian can confirm one example by
hand and it's trusted immediately.

```bash
python librarian_cli.py samples list

# run it for real, see the result, no logging yet
python librarian_cli.py samples preview \
  "SELECT COUNT(*) FROM idx_takearide_rides WHERE city = 'Paris'"

# happy with the result? curate it
python librarian_cli.py samples confirm \
  "how many rides happened in Paris" \
  "SELECT COUNT(*) FROM idx_takearide_rides WHERE city = 'Paris'"

python librarian_cli.py samples delete <entry_id>
```

`confirm` re-runs the SQL for real (same as `preview`) and, on success, writes it into the
decision ledger as librarian-approved — the agent prefers this shape for matching questions
from then on, no 3-success wait.

---

## 3. Knowledge base — standing rules and background facts

**What it is.** `rule` entries get stitched into every system prompt (always in effect).
`fact` entries only get pulled in when a message actually matches them.

**Scoping to datasets.** A `--domain` of `dataset:<index name or prefix>` limits a rule or
fact to sessions whose selected datasets match it, so it doesn't fill every other session's
prompt. `dataset:idx_takearide_` covers all seven takearide indexes;
`dataset:idx_takearide_vehicles` covers only that one. Any other domain (`tone`, `sql`, …)
applies everywhere. A session with no dataset selection, such as the CLI REPL, gets
everything.

```bash
python librarian_cli.py knowledge list

python librarian_cli.py knowledge add --kind rule --domain tone \
  --title "Cite the tool" \
  --text "Name the tool that produced a number, not just the number."

python librarian_cli.py knowledge add --kind fact --domain zoo-revenue \
  --title "Fiscal year" \
  --text "This dataset's fiscal year starts in July, not January."

python librarian_cli.py knowledge delete <entry_id>
```

---

## 4. Decision ledger — see what the agent trusts, and un-trust something

**What it is.** One entry per (tool, query shape): how many times it's succeeded, how many
times it's failed since, and whether it's librarian-approved or just organically earned.

```bash
python librarian_cli.py decisions list

# forget one entry -- it has to re-earn trust from scratch, it isn't blacklisted
python librarian_cli.py decisions reset <shape_key>
```

---

## 5. Scheduler jobs — see and cancel background work

```bash
python librarian_cli.py jobs list
python librarian_cli.py jobs cancel <job_id>
```

---

## 6. Sessions — trim history across accounts

**What it is.** The same keep-N-by-volume / keep-N-days-by-date trim every user has on
their own Sessions page, fanned out to any account (or all of them).

```bash
python librarian_cli.py sessions users

# keep the 20 most recent sessions for one user
python librarian_cli.py sessions trim --user alice --mode volume --value 20

# keep the last 30 days, for every user
python librarian_cli.py sessions trim --mode date --value 30
```

---

## 7. Shared cache — edit or pull back a shared answer

```bash
python librarian_cli.py shared list

python librarian_cli.py shared update <entry_id> "The corrected answer text."

python librarian_cli.py shared unshare <entry_id>
```

---

## 8. Usage report — find out where the deployment can improve

**What it is.** A read-only health check built from data the app already stores in
Dragonfly: the audit trail (one document per chat turn, from every door), the tool log, the
decision ledger, and the ops and workaround counters. It shows where users are badly served
— slow, failing, or re-asked answers, cache hits that look wrong, tools that keep erroring —
and points each problem at a fix you control from this page: a dataset description, a
knowledge rule, a sample query, or a named setting.

Every number is computed in `report.py`, not by a model. The optional AI recommendations
are one bounded LLM pass (at most 2000 tokens, 300 s timeout) that reads the finished
report and writes up to six prioritized actions, each citing its evidence. If the model is
slow or down, the numbers are still complete without it.

**Running it.** In the browser, use the **Usage Report** card on `/librarian`: pick 1, 7,
30 or 90 days, or 1 year, optionally tick *AI recommendations*, and click *Run report*. From
a terminal:

```bash
# last 7 days (the default); --days is clamped to 1-365
python librarian_cli.py report

# add the LLM recommendations (slower; waits up to --timeout, default 360 s)
python librarian_cli.py report --days 30 --ai

# just the storage section (the `storage` key below)
python librarian_cli.py storage
```

Both call `GET /librarian/report?days=N[&ai=1]`, which you can also call with `curl -u`.

**Saved reports.** Every report generated this way (the page's *Run report* button, the
`report` command, or the route itself) is saved in Dragonfly with no expiry, under an id
that is its UTC creation time to the millisecond, along with who ran it, the window and
whether it had AI recommendations. Saved reports outlive the audit data behind them (kept one
year), so they are the record to compare against over longer spans. The page lists them under *Saved reports* with a View button; from a
terminal:

```bash
python librarian_cli.py reports list                            # newest first, no bodies
python librarian_cli.py reports get 2026-12-03T15:50:06.123Z    # one in full
```

The `storage` command asks the route not to save (`save=0`), so it doesn't add a report each
time. Saved reports include the prompts and errors shown in the failures, slowest-calls and
re-ask tables, so they keep a copy of those user prompts for as long as the report is kept.

The window stops at one year because audit documents expire after `TOOL_LOG_TTL_SECONDS`
(one year); the cap follows that setting.
Turns audited before a field existed (tokens, tool calls, answer path) are left out of the
averages that need it, so older windows can show fewer "detailed" calls than total calls.

**What's in it** (top-level JSON keys):

| Key | What it tells you |
|---|---|
| `window` | Days covered, total calls, finished calls, and calls with full detail |
| `doors` | Per door (`browser`, `api`, `inbound_mcp`): share of traffic, error rate, p50/p95 latency split into queue wait and run time, tool use, cache hit rate, abandoned requests |
| `paths` | The same stats by *answer path* — how the chat node produced the reply (cache hit, tool loop, picker, confirmation request, refusal, …) |
| `backlog` | Requests still pending, abandoned (the door stopped waiting), oldest pending age, and unacknowledged stream entries |
| `reasks` | How often a user asked the same question again within 5 minutes (prompt vectors within cosine distance 0.25) — a sign the answer didn't land — with examples |
| `cache` | Semantic-cache hit rate and average hit distance against `CACHE_DISTANCE_THRESHOLD`, plus hits that look wrong (later forgotten or re-asked) |
| `tool_loop` | Share of tool-mode turns that answered, gave up, or ran out of `DFLY_TOOL_MAX_ROUNDS`; average tool calls and failed calls per answer |
| `friction` | Turns that stopped to ask the user something, and how often the user never followed up |
| `direct` | Calls that skip the chat stream (e.g. `confirm_command`, the Tools Form, SQL help), counted per door |
| `tools` | Per-tool call count, failure rate, and most common error |
| `slowest`, `failures` | The slowest calls and recent failures, with prompt and error text |
| `shapes` | Decision-ledger query shapes with their correction and confirmation counts |
| `top_cost` | Token spend per user (top 10) |
| `workarounds` | How often each of `agent.py`'s model-output workarounds fired |
| `storage` | Right now, not over the window: the 3 users holding the most data, each with total size, keys and sessions, broken down by category (account, sessions, facts, preferences, summaries, other memories, cached interactions, tool log, audit trail) and by Dragonfly type (`string`, `hash`, `list`, `set`, `zset`, `stream`, `json`, plus "+ vector" where the key holds an embedding). Also the totals for all users, and keys of sessions with no known owner |
| `findings` | Plain-language observations, each naming what to change |
| `saved` | The saved copy's `id` (UTC creation time) and `created_at`; absent when called with `save=0` |
| `recommendations` | Only with `ai=1`: the LLM's prioritized actions |

**Reading the findings.** The thresholds are deliberately conservative, so an empty
`findings` list on a quiet deployment is normal. What each one typically sends you to do:

- A tool or tool loop failing often, or one prompt shape corrected repeatedly → add a
  sample query (§2), a knowledge rule (§3), or a sharper dataset description (§1).
- Many re-asks, or cache hits that look wrong → tighten `CACHE_DISTANCE_THRESHOLD`; a very
  low hit rate → loosen it or have sessions opt in to shared memory.
- Long queue waits at a door → raise `API_WORKER_COUNT`; slow tool-loop turns → sample
  queries for those prompts or a lower `DFLY_TOOL_MAX_ROUNDS`.
- Abandoned or unacknowledged requests → check the worker log or `XPENDING` on the session
  request streams.
- A workaround that never fired across 50+ tool-mode turns → a candidate for removal from
  `agent.py`.

### Worked example: from a finding to a knowledge rule

A real pass on a cloud-hosted instance, start to finish.

**1. The report flags a failing tool.** A 2-day report on a takearide deployment had this
in `findings`:

```
sql_query failed 50% of 8 calls, most often with: "Error calling tool 'sql_query':
Expected a plain column reference, got: 'UPPER(COLOR)'". A sample query or knowledge
rule for that pattern guides the model.
```

The `slowest` and `failures` rows showed the questions behind it ("how many blue scooters
are there in the takearide system?"). The model was wrapping the column in `UPPER()` to
make the colour match case-blind.

**2. Find the cause before writing the rule.** The SQL translator behind `sql_query`
(`dragonfly_sql/translate.py`, `field_name`) rejects anything in WHERE or GROUP BY that
isn't a bare column name, so `UPPER(COLOR)`, `LOWER(...)` and `TRIM(...)` always fail. The
fix is to tell the model to write `COLOR = 'blue'` directly. That's a standing instruction
for every SQL question, not something specific to one dataset, so it's a `rule` (included
in every system prompt) rather than a `fact` (only pulled in when a message matches it).

**3. Check what's already there, so you don't add a duplicate.**

```bash
python librarian_cli.py --base-url http://<host>:<port> knowledge list
# => []
```

The built-in knowledge files under `knowledge/builtin/` are stored separately and don't
show up here; this only lists librarian-curated entries.

**4. Add the rule.** This is purely additive: it writes one new `curated_<ms>` entry and
clears the app's cached rules block so the rule applies from the next turn. No existing
key is touched, and no restart is needed.

```bash
python librarian_cli.py --base-url http://<host>:<port> knowledge add \
  --kind rule --domain sql \
  --title "Compare columns directly in sql_query" \
  --text "sql_query only accepts plain column names in WHERE and GROUP BY. Never wrap a column in a function such as UPPER(), LOWER(), or TRIM(). Write the comparison directly with the value as the user gave it, for example COLOR = 'blue'."
# => {"ok": true}
```

**5. Confirm it landed, and note the id.**

```bash
python librarian_cli.py --base-url http://<host>:<port> knowledge list
# => [{"entry_id": "curated_1796146926307", "title": "Compare columns directly in sql_query", ...}]
```

To undo it later: `knowledge delete curated_1796146926307`.

**6. Check that it worked.** After a few more colour questions, re-run the report. The
`tools` row for `sql_query` should show a lower `failure_rate`, and "Expected a plain column
reference" should no longer be its `top_error`.

Two things this pass turned up along the way:

- The connection flags go before the resource (see §0). The first attempt,
  `knowledge list --base-url ...`, failed with "unrecognized arguments".
- The instance was on plain `http://`, so Basic Auth sends the librarian password
  unencrypted on every call. On a hosted instance, rotate the seeded `dlpass26` and put TLS
  in front.

---

## 9. Approving a gated write — the one librarian action that isn't Basic Auth

**What it is.** A `redis_command` write, an unrecognized `redis_command` verb, or a
`sql_query` INSERT/UPDATE never runs on its own — the chat model only ever gets back a
message asking a human to confirm it verbatim. `confirm_command` is the one route that
actually runs it, and it's gated by a Bearer API key, not the librarian password, because
it's keyed to one account's chat session rather than the librarian role in general.

Mint a key once (password-gated, same as rotating a password — a leaked key can't mint its
own successor):

```bash
python librarian_cli.py mint-key
# => {"api_key": "..."}
```

Then approve a pending write from the session it came from:

```bash
# a flagged/unrecognized redis_command
python librarian_cli.py confirm-write --session s1 --api-key <key> \
  redis SET inventory:count 42

# a SQL write (librarian accounts only -- enforced server-side too)
python librarian_cli.py confirm-write --session s1 --api-key <key> \
  sql "UPDATE idx_zoo_revenue SET verified = 1 WHERE exhibit = 'reptile-house'"
```

`--user` defaults to whatever account minted the key (`--librarian-user`). Pass it
explicitly if you're approving a write that happened in someone else's session.

---

## Everything in one shot

```bash
python librarian_cli.py datasets list
python librarian_cli.py samples list
python librarian_cli.py knowledge list
python librarian_cli.py decisions list
python librarian_cli.py jobs list
python librarian_cli.py sessions users
python librarian_cli.py shared list
python librarian_cli.py report
```

