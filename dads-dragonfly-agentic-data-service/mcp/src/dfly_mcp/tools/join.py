# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Precompute cross-index joins Dragonfly has no native support for: find fields
two indexes share, then materialize a lightweight "bridge" index mapping
matching records across them.

Workflow: find_join_candidates(index) to discover joinable field/index pairs,
confirm one with the user, then build_join_index(index1, index2, field1) --
with demo=True first for a fast, bounded preview -- to actually populate it.
Once built, look up matches with search_tag(join_index, field, value) (or a raw
FT.SEARCH), then read the <index1>_key/<index2>_key fields off the result to
fetch the real matched records from each source index.

Two shapes of candidate: an exact shared field name on both sides (e.g. CITY
on both), or the common "id" pattern -- an entity's own identity field is
often just called "id" within its own record (redundant to call it e.g.
VEHICLE_ID there), but appears as "{ENTITY}_ID" in records that reference it
elsewhere (e.g. idx_takearide_rides.VEHICLE_ID pointing at
idx_takearide_vehicles.id). find_join_candidates surfaces both shapes;
build_join_index's field2 parameter lets the two sides use different field
names to actually build one.
"""

from typing import Optional

from ..app import mcp
from ..client import get_client
from ..config import INDEX_NAMESPACE
from .search import _index_fields, _parse_ft_info, ft_search, search_tag

_JOINABLE_TYPES = {"TAG", "NUMERIC", "TEXT"}
_SCAN_BATCH = 1000
_DEMO_ROW_CAP = 1000


def _derive_entity_name(index_name: str) -> str:
    """Best-effort singular entity name for an index, e.g.
    "idx_takearide_vehicles" -> "vehicles" -> "vehicle". Used to match a bare
    "id" field on one index against a "{entity}_ID"-style reference field on
    another. Naive: takes the index's last "_"-separated segment and strips a
    trailing "s"/"ies" -- good enough for typical plural index names, won't be
    perfect for irregular plurals or multi-word entity names."""
    name = index_name.rsplit("_", 1)[-1].lower()
    if name.endswith("ies"):
        return name[:-3] + "y"
    if name.endswith("s") and not name.endswith("ss"):
        return name[:-1]
    return name


@mcp.tool()
def find_join_candidates(index: str) -> list[dict]:
    """Find fields `index` shares with other indexes -- candidates for
    build_join_index. TAG, NUMERIC, and TEXT fields are considered (VECTOR/GEO/
    GEOSHAPE aren't meaningful join keys). Two shapes of candidate:

    - "exact_name": the same field name (case-insensitive) and type on both
      sides, e.g. CITY on both. own_field and other_field are the same name.
    - "id_reference": `index` has a bare "id" field and some other index has a
      same-typed "{entity}_ID"-style field that plausibly refers to it (or the
      reverse: `index` has an "{entity}_ID" field and another index has that
      entity's bare "id") -- e.g. idx_takearide_vehicles.id and
      idx_takearide_rides.VEHICLE_ID. own_field/other_field differ here, since
      the two sides use different names for the same logical value; build
      that with build_join_index(..., field1=own_field, field2=other_field).

    Returns [{"other_index": ..., "own_field": ..., "other_field": ...,
    "type": "TAG"|"NUMERIC"|"TEXT", "via": "exact_name"|"id_reference"}, ...].

    Note on TEXT: the join itself compares raw stored values directly (not a
    tokenized/full-text query), normalized case/whitespace-insensitively — an
    exact-value join, not a relevance match. Free-text fields are more likely
    than TAG to differ in casing/whitespace between two datasets even when
    "the same" (e.g. "New York" vs "new york "), so a TEXT join may need more
    scrutiny of the actual matched values than a TAG join would.
    """
    target_fields = {
        f["name"].lower(): (f["name"], f["type"])
        for f in _index_fields(index)
        if f["type"] in _JOINABLE_TYPES
    }
    if not target_fields:
        return []

    client = get_client()
    other_names = [
        n for n in client.execute_command("FT._LIST")
        if n != index and not n.startswith(INDEX_NAMESPACE)
    ]

    candidates = []

    # exact shared field name on both sides
    for other in other_names:
        for f in _index_fields(other):
            if f["type"] not in _JOINABLE_TYPES:
                continue
            match = target_fields.get(f["name"].lower())
            if match and match[1] == f["type"]:
                candidates.append({
                    "other_index": other, "own_field": match[0], "other_field": f["name"],
                    "type": f["type"], "via": "exact_name",
                })

    # `index`'s own bare "id", referenced elsewhere as "{entity}_ID"
    own_id = target_fields.get("id")
    if own_id is not None:
        own_id_name, own_id_type = own_id
        entity = _derive_entity_name(index)
        for other in other_names:
            for f in _index_fields(other):
                if f["type"] != own_id_type:
                    continue
                fname = f["name"].lower()
                if fname.endswith("_id") and fname[: -len("_id")] == entity:
                    candidates.append({
                        "other_index": other, "own_field": own_id_name, "other_field": f["name"],
                        "type": own_id_type, "via": "id_reference",
                    })

    # the reverse: `index` has "{entity}_ID", another index has that entity's bare "id"
    for name_lower, (real_name, ftype) in target_fields.items():
        if not name_lower.endswith("_id"):
            continue
        referenced_entity = name_lower[: -len("_id")]
        for other in other_names:
            if _derive_entity_name(other) != referenced_entity:
                continue
            other_id = next(
                (f for f in _index_fields(other) if f["name"].lower() == "id" and f["type"] == ftype),
                None,
            )
            if other_id is not None:
                candidates.append({
                    "other_index": other, "own_field": real_name, "other_field": other_id["name"],
                    "type": ftype, "via": "id_reference",
                })

    return candidates


def _normalize_join_value(value, field_type: str) -> str:
    """Canonicalize a field value for use as a join-grouping key. NUMERIC
    values can come back as "300", 300, or 300.0 depending on whether the
    source index is HASH- or JSON-backed -- normalize to a single form so
    semantically-equal values from either side actually match. TEXT values are
    free-form and more likely to differ in casing/surrounding whitespace
    between two datasets even when meant to be the same value -- fold case and
    strip whitespace so those still match."""
    if field_type == "NUMERIC":
        try:
            return repr(float(value))
        except (TypeError, ValueError):
            pass
        return str(value)
    if field_type == "TEXT":
        return str(value).strip().lower()
    return str(value)


def _scan_index_key_values(index: str, field: str, field_type: str) -> dict[str, list[str]]:
    """Return {normalized_value: [key, ...]} for every record in `index` where
    `field` is present, paginating through the whole index."""
    grouped: dict[str, list[str]] = {}
    offset = 0
    while True:
        page = ft_search(index=index, query="*", return_fields=[field], limit=_SCAN_BATCH, offset=offset)
        results = page["results"]
        if not results:
            break
        for doc in results:
            raw = doc["fields"].get(field)
            if raw is None:
                continue
            grouped.setdefault(_normalize_join_value(raw, field_type), []).append(doc["id"])
        offset += len(results)
        if offset >= page["total"] or len(results) < _SCAN_BATCH:
            break
    return grouped


@mcp.tool()
def build_join_index(
    index1: str,
    index2: str,
    field1: str,
    field2: Optional[str] = None,
    demo: bool = False,
    force: bool = False,
    max_rows: int = 50000,
) -> dict:
    """Materialize a join between index1 (on field1) and index2 (on field2),
    since Dragonfly has no native JOIN. field2 defaults to field1 -- the same
    field name on both sides -- but can be given explicitly when the two sides
    use different names for the same logical value (the "id" pattern: e.g.
    field1="id" on idx_takearide_vehicles, field2="VEHICLE_ID" on
    idx_takearide_rides -- see find_join_candidates, which surfaces this exact
    shape as "via": "id_reference"). Both fields must be the same TAG/NUMERIC/
    TEXT type.

    Writes one hash per matched (index1 record, index2 record) pair -- key
    join:{index1}:{index2}:{value}:{key1}:{key2} (index1/index2 sorted
    alphabetically together with their respective field, so joining A,B and
    B,A always produce the same result), fields {index1}_key: key1,
    {index2}_key: key2, plus the join value stored under field1 (and field2
    too, if it's a different name, so the bridge is queryable by either side's
    original field name). If at least one pair is created, also creates
    idx_join_{index1}_{index2} (PREFIX join:{index1}:{index2}:, all value/key
    fields schema'd as TAG regardless of the source fields' own type --
    exact-value lookup is all this bridge is for). Query it afterward with
    search_tag(idx_join_x_y, field1_or_field2, value) or a raw FT.SEARCH, then
    fetch the real records using the *_key fields from the match.

    Always a full rebuild: any existing join:{index1}:{index2}:* keys and the
    join index are dropped first, since source data changes over time and a
    stale join is worse than no join.

    demo=True caps writes at 1000 pairs (still scans both indexes fully for an
    accurate match count, just stops writing after 1000) -- a fast, safe way
    to preview a join before committing to the full build. force=True instead
    overrides the max_rows safety cap for a full build. Setting both raises an
    error -- they're different modes (bounded preview vs. deliberate override).

    Runs as a single call -- no further LLM involvement once invoked, so the
    scan/write work here costs zero additional tokens.
    """
    if demo and force:
        raise ValueError("demo and force are mutually exclusive — demo already bounds the build size.")

    field2 = field2 or field1
    (index1, field1), (index2, field2) = sorted([(index1, field1), (index2, field2)])

    fields1 = {f["name"]: f["type"] for f in _index_fields(index1)}
    fields2 = {f["name"]: f["type"] for f in _index_fields(index2)}
    if field1 not in fields1:
        raise ValueError(f"'{field1}' must exist on {index1}.")
    if field2 not in fields2:
        raise ValueError(f"'{field2}' must exist on {index2}.")
    if fields1[field1] not in _JOINABLE_TYPES or fields1[field1] != fields2[field2]:
        raise ValueError(
            f"'{field1}' on {index1} and '{field2}' on {index2} must be the same TAG/NUMERIC/TEXT "
            f"type (got {fields1[field1]!r} vs {fields2[field2]!r})."
        )
    field_type = fields1[field1]

    client = get_client()
    if not demo and not force:
        num_docs1 = _parse_ft_info(client.execute_command("FT.INFO", index1)).get("num_docs") or 0
        num_docs2 = _parse_ft_info(client.execute_command("FT.INFO", index2)).get("num_docs") or 0
        if num_docs1 > max_rows or num_docs2 > max_rows:
            raise ValueError(
                f"{index1} has {num_docs1} docs and {index2} has {num_docs2} docs — scanning both "
                f"fully before even checking match counts risks being slow. Pass demo=True for a "
                f"bounded 1000-row preview, or force=True to proceed with the full scan/build."
            )

    grouped1 = _scan_index_key_values(index1, field1, field_type)
    grouped2 = _scan_index_key_values(index2, field2, field_type)
    matched_values = [v for v in grouped1 if v in grouped2]
    total_pairs = sum(len(grouped1[v]) * len(grouped2[v]) for v in matched_values)

    if not demo and not force and total_pairs > max_rows:
        raise ValueError(
            f"This join would create {total_pairs} rows, over max_rows={max_rows}. Pass demo=True "
            "for a bounded 1000-row preview, or force=True to build the full join."
        )

    prefix = f"join:{index1}:{index2}:"
    join_index_name = f"idx_join_{index1}_{index2}"

    for old_key in client.scan_iter(match=f"{prefix}*", count=1000):
        client.delete(old_key)
    try:
        client.execute_command("FT.DROPINDEX", join_index_name)
    except Exception:
        pass

    row_cap = _DEMO_ROW_CAP if demo else None
    pairs_created = 0
    pipe = client.pipeline(transaction=False)
    pipe_size = 0
    for value in matched_values:
        if row_cap is not None and pairs_created >= row_cap:
            break
        for k1 in grouped1[value]:
            if row_cap is not None and pairs_created >= row_cap:
                break
            for k2 in grouped2[value]:
                if row_cap is not None and pairs_created >= row_cap:
                    break
                join_key = f"{prefix}{value}:{k1}:{k2}"
                mapping = {f"{index1}_key": k1, f"{index2}_key": k2, field1: value, field2: value}
                pipe.hset(join_key, mapping=mapping)
                pairs_created += 1
                pipe_size += 1
                if pipe_size >= 1000:
                    pipe.execute()
                    pipe = client.pipeline(transaction=False)
                    pipe_size = 0
    if pipe_size:
        pipe.execute()

    result = {
        "join_index": None,
        "prefix": prefix,
        "field1": field1,
        "field2": field2,
        "pairs_created": pairs_created,
        "distinct_values_matched": len(matched_values),
        "total_matched_pairs_available": total_pairs,
        "demo": demo,
    }
    if pairs_created == 0:
        return result

    value_fields = list(dict.fromkeys([field1, field2]))  # dedupe while preserving order
    client.execute_command(
        "FT.CREATE", join_index_name, "ON", "HASH", "PREFIX", "1", prefix,
        "SCHEMA", *[tok for f in value_fields for tok in (f, "TAG")],
        f"{index1}_key", "TAG", f"{index2}_key", "TAG",
    )
    result["join_index"] = join_index_name
    return result


def _join_bridge_endpoints(join_index: str) -> tuple[str, str]:
    """Given a join_index built by build_join_index, return the two source
    index names it bridges, read off its own schema's "{index}_key" fields
    (robust regardless of how the index names themselves are punctuated --
    doesn't string-split the join_index's own compound name). Raises
    ValueError with a build_join_index pointer if `join_index` doesn't exist
    or isn't a join bridge -- this is the "only available once a join build
    has succeeded" gate: nothing here works until one has been built.
    """
    try:
        schema = _index_fields(join_index)
    except Exception as e:
        raise ValueError(
            f"'{join_index}' doesn't exist. Build it first with build_join_index "
            f"(see find_join_candidates for what's joinable)."
        ) from e
    key_fields = [f["name"] for f in schema if f["name"].endswith("_key")]
    if len(key_fields) != 2:
        raise ValueError(f"'{join_index}' isn't a join bridge index built by build_join_index.")
    return key_fields[0][: -len("_key")], key_fields[1][: -len("_key")]


@mcp.tool()
def query_via_join(
    join_index: str,
    source_index: str,
    source_query: str,
    target_field: str,
    limit: int = 20,
) -> dict:
    """Two-hop lookup through an already-built join: filter `source_index`
    with `source_query` (same query syntax as ft_search, e.g.
    '@START_ADDRESS:"123 Main St"'), follow `join_index` (built by
    build_join_index) to the matching records in the OTHER index it bridges,
    and return `target_field` from each of those -- e.g. filter
    idx_takearide_rides by start address, follow the join to the matched
    vehicles, and return each one's VEHICLE_TYPE, using the join as a bridge
    between two otherwise-unrelated entities.

    Requires join_index to already exist -- there's nothing to chain through
    until build_join_index has succeeded for this pair. If it doesn't exist
    yet, this raises an error pointing at find_join_candidates/build_join_index
    rather than a raw Redis error.

    Results are deduplicated to a distinct set of target records (by their
    key), each still carrying one example source_key it was reached from for
    traceability -- not one row per (source, target) pair, since a single
    target can legitimately be reached from several matching source records.

    total_source_matches counts everything source_query matched, even records
    with no join partner (join fields aren't always populated on every record
    -- e.g. an index can mix per-user records with generic/template ones that
    have no user_id at all). If len(results) is much smaller than
    total_source_matches, that's the tell, not a bug -- most of what matched
    just doesn't participate in this join.
    """
    index1, index2 = _join_bridge_endpoints(join_index)
    if source_index == index1:
        target_index = index2
    elif source_index == index2:
        target_index = index1
    else:
        raise ValueError(f"'{source_index}' isn't one of the indexes {join_index} bridges: {index1}, {index2}.")
    source_key_field = f"{source_index}_key"
    target_key_field = f"{target_index}_key"

    source_matches = ft_search(index=source_index, query=source_query, no_content=True, limit=limit)
    source_keys = [d["id"] for d in source_matches["results"]]
    if not source_keys:
        return {"source_index": source_index, "target_index": target_index, "total_source_matches": 0, "results": []}

    bridge = search_tag(index=join_index, field=source_key_field, value=source_keys, limit=min(limit * 20, 1000))

    seen_targets: set[str] = set()
    target_pairs: list[tuple[str, str]] = []  # (target_key, source_key)
    for row in bridge["results"]:
        target_key = row["fields"].get(target_key_field)
        if not target_key or target_key in seen_targets:
            continue
        seen_targets.add(target_key)
        target_pairs.append((target_key, row["fields"].get(source_key_field)))

    target_info = _parse_ft_info(get_client().execute_command("FT.INFO", target_index))
    # target_field is the schema's alias, not necessarily the real path -- e.g.
    # a JSON index can declare PROMO_CODE as an alias for the actual $.code.
    # Resolve it via the schema instead of guessing "$.{target_field}".
    field_spec = next((f for f in _index_fields(target_index) if f["name"] == target_field), None)
    if field_spec is None:
        raise ValueError(f"'{target_field}' isn't a field on {target_index}.")
    path = field_spec["path"] or target_field

    client = get_client()
    results = []
    if target_info.get("key_type") == "JSON":
        target_keys = [k for k, _ in target_pairs]
        values = client.json().mget(target_keys, path) if target_keys else []
        for (target_key, source_key), value in zip(target_pairs, values):
            results.append({"source_key": source_key, "target_key": target_key, target_field: value[0] if value else None})
    else:
        pipe = client.pipeline(transaction=False)
        for target_key, _ in target_pairs:
            pipe.hget(target_key, path)
        values = pipe.execute() if target_pairs else []
        for (target_key, source_key), value in zip(target_pairs, values):
            results.append({"source_key": source_key, "target_key": target_key, target_field: value})

    return {
        "source_index": source_index,
        "target_index": target_index,
        "total_source_matches": source_matches["total"],
        "results": results,
    }
