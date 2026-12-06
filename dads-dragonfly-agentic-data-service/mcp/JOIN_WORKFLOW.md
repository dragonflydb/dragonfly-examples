# Cross-index joins: workflow and worked example

Dragonfly/RediSearch has no native JOIN. `find_join_candidates`,
`build_join_index`, and `query_via_join` (in `src/dfly_mcp/tools/join.py`) fake
one by precomputing a lightweight "bridge" index that maps matching records
across two indexes, built once (or on demand) rather than joined at query
time. This doc walks through the real workflow used to build one, as a
repeatable strategy for future datasets — every command and output below is
from an actual run, not a hypothetical (except the "id pattern" section, which
uses a small synthetic example since this dataset doesn't happen to contain
that shape — see below).

## The workflow

1. **Discover candidates** — `find_join_candidates(index)`. Read-only, cheap,
   safe to call on anything. Surfaces two shapes of candidate (see "two shapes
   of candidate" below).
2. **Preview before committing** — `build_join_index(index1, index2, field1, demo=True)`.
   Always do this before a full build. It scans both indexes fully (needed for
   an accurate count) but caps writes at 1000 rows, so it's fast and leaves a
   small, disposable bridge index you can inspect and then drop.
3. **Judge the preview's numbers** (see "reading the numbers" below) — decide
   whether this is actually a good join key before spending real keyspace on
   it.
4. **Build for real** — `build_join_index(index1, index2, field1, force=True)`
   (needed once projected size exceeds `max_rows`, default 50,000). This is
   always a full rebuild: old data under the same prefix is dropped first, so
   rerunning it later to pick up source-data changes is safe and idempotent.
5. **Query the result directly** — `search_tag(join_index, field, value)` or a
   raw `FT.SEARCH`, then follow the `<index1>_key`/`<index2>_key` fields on
   each match back to the real records.
6. **Or chain a filtered lookup through it** — `query_via_join(join_index,
   source_index, source_query, target_field)`: filter one side of the join on
   some unrelated field, follow the bridge, and read an attribute straight off
   the matched records on the other side, in one call.

Nothing here goes through an LLM once step 2, 4, or 6 is invoked — each is one
tool call that runs its scan/write/lookup loop as plain Python/Redis
operations. The only token cost is deciding *to* call it.

## Two shapes of candidate

`find_join_candidates` returns entries shaped
`{"other_index", "own_field", "other_field", "type", "via"}`. `via` is one of:

- **`"exact_name"`** — the same field name (case-insensitive) and type exist
  on both sides, e.g. `CITY` on both. `own_field`/`other_field` are identical.
- **`"id_reference"`** — a common pattern this dataset's schema mostly avoids
  by aliasing, but many real datasets don't: an entity's own identity field is
  often just called `id` within its own record (redundant to call it e.g.
  `WIDGET_ID` there), but appears as `{ENTITY}_ID` in records that reference
  it elsewhere. `own_field`/`other_field` differ here, since the two sides
  genuinely use different names for the same logical value. Detected in both
  directions: `index` having a bare `id` referenced elsewhere, or `index`
  having an `{ENTITY}_ID` that references another index's bare `id`. The
  entity name is derived from the *other* index's own name (last
  underscore-separated segment, naively singularized), so this is a heuristic
  match, not a schema-declared relationship — always preview before building.

`build_join_index` takes `field1`/`field2` (not one shared `field`) precisely
so these two differently-named sides can be joined — `field2` defaults to
`field1` for the common same-name case, so nothing about the `exact_name`
workflow below changes.

## Worked example (exact_name / same-name fields)

The dataset has several `takearide_*` indexes. Step 1, run against
`idx_takearide_users`:

```
find_join_candidates(index="idx_takearide_users")
```

```json
[{"other_index": "idx_takearide_rides", "own_field": "CITY", "other_field": "CITY", "type": "TAG", "via": "exact_name"},
 {"other_index": "idx_takearide_vehicle_location_histories", "own_field": "CITY", "other_field": "CITY", "type": "TAG", "via": "exact_name"},
 {"other_index": "idx_takearide_coincidental_promo_code_by_user", "own_field": "CITY", "other_field": "CITY", "type": "TAG", "via": "exact_name"},
 {"other_index": "idx_takearide_coincidental_promo_code_by_user", "own_field": "USER_ID", "other_field": "USER_ID", "type": "TEXT", "via": "exact_name"}]
```

Two candidates showed up here (`CITY` and `USER_ID`), and they behave very
differently.

### A bad candidate: CITY

`CITY` is shared by several indexes, so it looks appealing at first glance.
Preview it:

```
build_join_index(index1="idx_takearide_users", index2="idx_takearide_rides",
                  field1="CITY", demo=True)
```

```json
{
  "join_index": "idx_join_idx_takearide_rides_idx_takearide_users",
  "field1": "CITY", "field2": "CITY",
  "pairs_created": 1000,
  "distinct_values_matched": 9,
  "total_matched_pairs_available": 30543096327,
  "demo": true
}
```

**30.5 billion** projected rows. `CITY` is a low-cardinality grouping field (9
distinct city names) shared by two large indexes (~436k and ~581k records) —
almost every record on one side matches almost every record on the other, for
each city. This is a categorical attribute, not a foreign key, and building it
for real would try to write 30 billion hash keys. This is exactly what the
preview step is for: `total_matched_pairs_available` vs `distinct_values_matched`
gives you the average fan-out per value (`30,543,096,327 / 9` ≈ 3.4 billion
here) — a huge number relative to the size of either index is the tell.

### A good candidate: USER_ID

```
build_join_index(index1="idx_takearide_users",
                  index2="idx_takearide_coincidental_promo_code_by_user",
                  field1="USER_ID", demo=True)
```

```json
{
  "join_index": "idx_join_idx_takearide_coincidental_promo_code_by_user_idx_takearide_users",
  "field1": "USER_ID", "field2": "USER_ID",
  "pairs_created": 1000,
  "distinct_values_matched": 78223,
  "total_matched_pairs_available": 223056,
  "demo": true
}
```

Average fan-out here is `223,056 / 78,223` ≈ 2.85 — a real identifier, matched
against a handful of promo-code records per user, not a categorical explosion.
This is a genuine foreign-key-style relationship and worth building fully.

Note this candidate is TEXT, not TAG — `find_join_candidates` and
`build_join_index` both support TAG/NUMERIC/TEXT. TEXT join values are
compared as plain strings after scanning (never as a tokenized search), but
are normalized case/whitespace-insensitively since free-text fields are more
prone to incidental casing/whitespace differences between datasets than TAG
values are.

### Building it for real

Both source indexes are well over the default `max_rows=50000`, so this needs
`force=True`:

```
build_join_index(index1="idx_takearide_users",
                  index2="idx_takearide_coincidental_promo_code_by_user",
                  field1="USER_ID", force=True)
```

Completed in 32.7s:

```json
{
  "join_index": "idx_join_idx_takearide_coincidental_promo_code_by_user_idx_takearide_users",
  "prefix": "join:idx_takearide_coincidental_promo_code_by_user:idx_takearide_users:",
  "field1": "USER_ID", "field2": "USER_ID",
  "pairs_created": 223095,
  "distinct_values_matched": 78241,
  "total_matched_pairs_available": 223095,
  "demo": false
}
```

(The exact counts drifted slightly from the demo preview run a few minutes
earlier — 223,056 vs 223,095 pairs — because this is live, actively-changing
data, not a static snapshot. Re-running `build_join_index` later to refresh
against current data is expected and safe.)

### Querying the result directly

```
search_tag(index="idx_join_idx_takearide_coincidental_promo_code_by_user_idx_takearide_users",
           field="USER_ID", value="0555b3d6-8f5f-4ddd-b907-84c5ccc341d0")
```

Returned 12 matches (not the 1-3 you might expect for one user's promo codes)
— because the underlying `idx_takearide_users` index turned out to have
duplicate records for this same person, differing only in how "Washington DC"
is spelled in their key (`washington dc` vs `washington_dc`). Each duplicate
correctly cross-joins against that user's ~6 promo codes. This isn't a join
bug — it's the join accurately surfacing a pre-existing data-quality issue in
the source index, which is itself a useful thing to learn from building the
join. Each result row carries `idx_takearide_users_key` and
`idx_takearide_coincidental_promo_code_by_user_key` — fetch those directly
(`HGETALL`/`JSON.GET`) to get the real joined records.

### Chaining a filtered lookup through the join

Rather than looking up one known value, filter one side on something
unrelated to the join field and follow it straight through to an attribute on
the other side:

```
query_via_join(join_index="idx_join_idx_takearide_coincidental_promo_code_by_user_idx_takearide_users",
               source_index="idx_takearide_coincidental_promo_code_by_user",
               source_query='@CITY:{paris}', target_field="NAME", limit=5)
```

```json
{
  "source_index": "idx_takearide_coincidental_promo_code_by_user",
  "target_index": "idx_takearide_users",
  "total_source_matches": 12911,
  "results": [
    {"source_key": "takearide:user_promo_code:paris_93fc7975-8825-45f7-bc24-4b5fd0ebf75d_0e886c74-7cf3-46c6-989a-48a6aab0aa05",
     "target_key": "takearide:user:paris_93fc7975-8825-45f7-bc24-4b5fd0ebf75d", "NAME": "Jessica Nelson"},
    {"source_key": "takearide:user_promo_code:paris_66f3d951-f7c9-476f-bac7-24348ae35d51_fae52261-62de-4402-9d0a-f378dd00c8de",
     "target_key": "takearide:user:paris_66f3d951-f7c9-476f-bac7-24348ae35d51", "NAME": "Amy Blevins"}
  ]
}
```

Filtered promo codes by city (nothing to do with `USER_ID`), followed the
bridge, and got real names back — a two-hop lookup in one call. Watch
`total_source_matches` vs `len(results)`: if it's much smaller, most of what
matched the filter simply has no join partner (this index actually mixes two
record populations — generic promo-code templates with no `user_id` at all,
and per-user instances that have one — a filter that happens to match mostly
templates will correctly return few or no results even with thousands of
source matches).

## The "id" pattern (id_reference)

This dataset's schema happens to avoid the pattern by aliasing every entity's
`id`-shaped field to something already matching the referencing side (e.g.
`idx_takearide_users` aliases its own `$.id` to `USER_ID`, the same name
`idx_takearide_coincidental_promo_code_by_user` uses) — so `exact_name`
already covered it here. Since many real datasets won't be aliased that
conveniently, here's the shape illustrated with a small synthetic example:

```
# idx_test_widgets: ON HASH, SCHEMA id TAG, COLOR TAG
# idx_test_orders:  ON HASH, SCHEMA WIDGET_ID TAG, QTY NUMERIC

find_join_candidates(index="idx_test_widgets")
```

```json
[{"other_index": "idx_test_orders", "own_field": "id", "other_field": "WIDGET_ID",
  "type": "TAG", "via": "id_reference"}]
```

```
build_join_index(index1="idx_test_widgets", index2="idx_test_orders",
                  field1="id", field2="WIDGET_ID", force=True)
```

```json
{
  "join_index": "idx_join_idx_test_orders_idx_test_widgets",
  "field1": "WIDGET_ID", "field2": "id",
  "pairs_created": 3, "distinct_values_matched": 2,
  "total_matched_pairs_available": 3, "demo": false
}
```

(`field1`/`field2` came back swapped from how they were passed in — `index1`/
`index2` get sorted alphabetically together with their respective field name,
so the reported order always matches whichever index ended up first.) The
bridge is queryable by *either* original field name — `search_tag(join_index,
"id", "w-100")` and `search_tag(join_index, "WIDGET_ID", "w-100")` return the
same rows, since both names get written to (and schema'd on) every bridge
hash.

## Applying this to a new dataset

1. Run `find_join_candidates` on the index you actually care about first —
   don't guess at field names. Check both `exact_name` and `id_reference`
   results.
2. For every candidate, run `build_join_index(..., demo=True)` before doing
   anything else. It's cheap and disposable.
3. Compute (or just eyeball) `total_matched_pairs_available` relative to
   `distinct_values_matched`. A low average (a handful of matches per value) is
   a real relationship. A number in the millions/billions relative to either
   source index's size means the field is a category, not a key — don't force
   it.
4. Prefer fields that look like identifiers (UUIDs, IDs, codes) over fields
   that look like groupings (city, status, category, color) — this is exactly
   the CITY-vs-USER_ID distinction above, and it generalizes: the same
   TAG-shaped field can be either, so the preview numbers matter more than the
   field's type or name.
5. For `id_reference` candidates specifically, remember the entity-name match
   is a naive heuristic (last name segment, naive singularization) — double
   check it actually refers to the right thing before building, especially
   for irregular plurals or compound index names.
6. Only pass `force=True` once the preview numbers look sane for the real
   source-index sizes involved. Don't force a build whose preview already
   showed you a billion-row problem.
7. Once built, prefer `query_via_join` over manually chaining `search_tag`
   calls yourself when the goal is "filter A on X, get attribute Y from B" --
   it's the same amount of work in one call instead of two, and handles
   schema-alias resolution (a field's declared name vs its real storage path)
   for you.
