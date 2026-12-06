# MCP client test: dataset selection (DADS) over the inbound MCP server

Date: 2026-10-13/14. Tester: Claude Code acting as an MCP client of `inbound_mcp.py`.

## Goal

Act as an MCP client, select every takearide table as the session's datasets, and use only
the MCP interface to discover 30 facts about the takearide system. Along the way, check that
the session's dataset selection holds.

## Setup

- **Account:** `claude_mcp_tester`, role `user`. Created through the running web app's
  `/user/new` page, with an API key minted through `POST /u/<user>/api/key`. This setup step
  is the only part that didn't go through MCP.
- **MCP server:** `inbound_mcp.py -U rediss://default:****@r9827zzxw.dragonflydb.cloud:6385`,
  launched over stdio by a FastMCP client (`fastmcp` 3.4.8). The account ID and key came
  from `DFLY_USER_ID` and `DFLY_API_KEY`.
- **LLM:** `gpt-5-nano` at `https://api.openai.com/v1`, with `LLM_TEMPERATURE_CHAT`,
  `LLM_TEMPERATURE_EXTRACTION` and `LLM_TEMPERATURE_TOOLS` all set to `1` and
  `LLM_EXTRA_BODY_TUNING=false`.
- **Session:** `claude-dads-mcp-1`. The client ran in five batches and started a new MCP
  server process for each batch. The session's selection and history are stored in
  Dragonfly, so they carried over between batches.
- **Volume:** 38 MCP tool calls in total. Tool-mode `ask` calls took 12 to 25 s each, and
  `describe_table` calls took about 0.1 s.

## Interaction

### 1. Discovery (no LLM)

`list_datasets` returned 9 datasets. Seven of them are the takearide tables:

| Table | Columns (`describe_table`) |
|---|---|
| `idx_takearide_coincidental_promo_code_by_user` | CITY, EXPIRATION_TIME, PROMO_CODE, RULE_TYPE, RULE_VALUE, TIMESTAMP, USAGE_COUNT, USER_ID |
| `idx_takearide_promo_codes` | CODE, CREATION_TIME, DESCRIPTION, EXPIRATION_TIME, RULE_TYPE, RULE_VALUE |
| `idx_takearide_rides` | CITY, END_ADDRESS, END_TIME, REVENUE, RIDER_ID, START_ADDRESS, START_TIME, VEHICLE_CITY, VEHICLE_ID |
| `idx_takearide_user_promo_codes` | CITY, PROMO_CODE, TIMESTAMP, USAGE_COUNT, USER_ID |
| `idx_takearide_users` | ADDRESS, CITY, CREDIT_CARD, NAME, USER_ID |
| `idx_takearide_vehicle_location_histories` | CITY, GEO, RIDE_ID, TIMESTAMP |
| `idx_takearide_vehicles` | BRAND, COLOR, CREATION_TIME, CURRENT_CITY, CURRENT_STATUS, STREET_ADDRESS, VEHICLE_ID, VEHICLE_TYPE |

The other two datasets are `idx_musicequipment_reviews` and `idx_zoo_revenue`.

### 2. Dataset selection

The session's first call was `ask(..., tool_mode=True, datasets=[all 7 takearide tables])`.
It saved the selection and answered the question. Every later call left `datasets` out.

### 3. Checks that the selection holds

| Call | Result | Verdict |
|---|---|---|
| `ask` about the average music review rating | Model replied it saw no music reviews dataset among the available indexes | Held, though the reply asks the user to name an index instead of saying the data is outside the session |
| `ask_guided(table="idx_musicequipment_reviews")` | Refused: "'idx_musicequipment_reviews' isn't one of this session's datasets (…7 takearide tables…)" | Held |
| `ask(datasets=["idx_zoo_revenue"])` on the same session | Refused: "This session's datasets are already set to […] and can't change." | Held |

### 4. Checks on the 1000-group guard

| Question | Result |
|---|---|
| "Which rider has taken the most rides? Top 3" (top-N over ~1921 riders) | Answered. The top-N query passed the guard. |
| "Show the number of rides for every rider, all of them." | Guard question returned: "…grouping by 'RIDER_ID', which gives about 1921 groups, more than the 1000-group limit… Reply "yes" to run it anyway…" |
| Follow-up `ask("yes")` | **Did not run the override.** The model answered with a top-10 rider list instead. |

## The 30 facts

Each fact comes from an `ask` (tool mode) answer. Where two answers can be checked against
each other, they agree: total revenue ÷ ride count = 49.10, the average the agent reported,
and the vehicle counts by type and by status both sum to the vehicle total.

| # | Fact | Source question |
|---|---|---|
| 1 | There are 167,559 vehicles. | How many vehicles in total? |
| 2 | There are 5,576 rides. | How many rides? |
| 3 | Total ride revenue is 273,788. | Total revenue? |
| 4 | Average revenue per ride is 49.10. | Average revenue per ride? |
| 5 | Paris has the most rides (664), then Seattle (651), Amsterdam (623), Rome (621), New York (621). | Top 5 cities by rides |
| 6 | There are 3,974 users. | How many users? |
| 7 | Seattle has the most users (468), then San Francisco (462) and Rome (453). | Top 3 cities by users |
| 8 | Vehicle types are split almost evenly: scooter 56,088, skateboard 55,837, bike 55,634. | Vehicles per type |
| 9 | 111,925 vehicles (about 67%) have no BRAND value. | Top 3 brands |
| 10 | The most common named brands are Santa Cruz (8,039) and Fuji (8,009). | Top 3 brands |
| 11 | The most common colors are yellow (33,611), green (33,596) and red (33,489). | Top 3 colors |
| 12 | Vehicle status: 92,238 in_use, 66,758 available, 8,563 lost. | Vehicles per status |
| 13 | Los Angeles has the most vehicles (18,876), then Seattle (18,684) and Rome (18,662). | Top 3 cities by vehicles |
| 14 | The highest revenue from a single ride is 99. | Highest and lowest ride revenue |
| 15 | The lowest revenue from a single ride is 0. | Highest and lowest ride revenue |
| 16 | Paris has the highest total ride revenue (32,944), then Boston (31,799) and Seattle (31,106). | Top 3 cities by revenue |
| 17 | There are 1,429 promo codes. | Promo codes and RULE_TYPE |
| 18 | Every promo code has RULE_TYPE `percent_discount`. | Promo codes and RULE_TYPE |
| 19 | There are 65,448 vehicle location history records. | Location history count |
| 20 | The user promo codes table has 1,276 records. | User promo codes |
| 21 | Total promo USAGE_COUNT across users is 1,307. | User promo codes |
| 22 | The coincidental promo code by user table has 2,705 records. | Coincidental promo count |
| 23 | Promo RULE_VALUE is stored as text, and the minimum and maximum are both "10%", so every code is a 10% discount. | RULE_VALUE stats |
| 24 | The earliest ride started 2018-12-04 03:04:05 UTC (START_TIME is epoch milliseconds). | START_TIME range |
| 25 | The latest ride started 2026-08-03 12:46:08 UTC. | START_TIME range |
| 26 | The busiest rider (`7ae147ae-147a-4000-8000-000000000018`) took 28 rides. The next two took 26 and 25. | Top 3 riders |
| 27 | There are about 1,921 distinct riders. This number comes from the guard's cardinality estimate. | "Every rider" question |
| 28 | 57 rides earned zero revenue. | Zero-revenue rides |
| 29 | Average ride revenue in New York is 49.11, close to the overall average. | New York average |
| 30 | 966 vehicles in Rome are marked lost. | Rome lost vehicles |

## Findings

1. **Dataset selection works over MCP.** The first call saved the selection. Later calls
   reused it without passing `datasets`. Attempts to reach other datasets, or to change the
   selection, were refused.
2. **The cardinality override can't be approved over MCP.** The guard asks the question, but
   only the web app's chat node handles the "yes". The MCP and CLI path sends "yes" to the
   model as an ordinary message. Also, pending approvals live in process memory, so a client
   that restarts the server between calls, as this one did, would lose them even if MCP
   handled "yes".
3. **Some answers name tools the account can't use.** Several replies say "numeric_aggregate
   returned …", but a `user`-role account only has `sql_query` bound (`agent.py:294`). This
   is probably the model naming the wrong tool. Over MCP the raw tool log isn't returned, so
   I couldn't check which tool actually ran.
4. **Out-of-scope questions get a vague reply in free-form `ask`.** For the music question,
   the model asked the user to name the index instead of saying that the data isn't part of
   this session. It also added a relevance warning that didn't apply. `ask_guided` gives the
   clear refusal.
5. **The agent sometimes asks for clarification.** For "how many distinct cities in rides" it
   asked whether to count CITY, VEHICLE_CITY or both, and didn't answer. Through `ask`, the
   client has to send another turn to get the number.
6. **Data quality.** About two thirds of vehicles have no BRAND. RULE_VALUE is text ("10%"),
   so the agent can't compute numeric aggregates on it.
