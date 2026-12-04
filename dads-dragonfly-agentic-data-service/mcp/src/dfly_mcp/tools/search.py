# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""RediSearch-style querying against Dragonfly's built-in search (FT.* commands).

Workflow: don't guess which index answers a question. Call list_search_indexes first,
pick the most likely match by name/fields, then run sample_data on it to pull a few
sample records (or ft_search with limit=1 for just one). Show the user the candidate
index and those sample records and get their confirmation before running the real query.

Dragonfly quirks worth knowing (see dragonfly-skills.md):
- Exact-match/dotted-namespace fields should be schema'd as TAG, not TEXT — Dragonfly's
  TEXT tokenizer splits on dots, so a value like "user.long_term" isn't matchable as a
  whole word in a TEXT field. Query TAG fields with `@field:{value}` syntax.
- For vector KNN queries, request the distance via an explicit `AS` alias in the query
  (e.g. `=>[KNN 10 @vec $v AS dist]`) rather than relying on `$YIELD_DISTANCE_AS`, which
  Dragonfly ignores.
- On a JSON index (FT.CREATE ... ON JSON ...), a search with no RETURN clause comes back
  with a single "$" field holding the *entire* document as a JSON-encoded string, not the
  per-field values you get from a HASH index. ft_search below decodes that "$" field back
  into a real object automatically. Use return_fields (RETURN) to get individual JSONPath
  aliases as already-decoded scalars instead of the whole document.
- ft_search always excludes VECTOR fields from results (raw embeddings aren't
  human-readable and bloat the response). Use vector_search for meaning-based/similarity
  queries against those fields instead.
- For any counting/quantity question ("how many X", "count by Y"), prefer ft_aggregate
  with a pipeline like "groupby 1 @<thing-asked-for> reduce count 0 as num" over
  ft_search + counting results client-side.
"""

import json
import re

from ..app import mcp
from ..client import get_client
from ..config import INDEX_NAMESPACE
from ._coerce import coerce_dict, coerce_list
import sys
from typing import Optional


# Upper bound on any tool's `limit` argument, so an ad-hoc query the agent
# builds (e.g. via build_filter_query) can't request an unbounded result set.
MAX_LIMIT = 200


def _rows_to_dicts(rows: list) -> list[dict]:
    return [dict(zip(row[0::2], row[1::2])) for row in rows if isinstance(row, list)]


_TAG_ESCAPE_RE = re.compile(r'([,.<>{}\[\]"\':;!@#$%^&*()\-+=~\s])')


def _escape_tag_value(value: object) -> str:
    """Escape a literal value for use inside @field:{...} TAG query syntax —
    RediSearch/Dragonfly treats spaces and punctuation as special inside TAG
    braces (e.g. space acts as an OR separator) unless backslash-escaped."""
    return _TAG_ESCAPE_RE.sub(r"\\\1", str(value))


def _build_filter_clause(field: str, value: object, field_type: str | None) -> str:
    """Build one `@field:...` query clause, picking the right syntax for the
    field's actual type (TAG needs {escaped}, NUMERIC needs [lo hi], TEXT is
    plain/quoted) instead of leaving that guesswork to the caller."""
    if field_type == "NUMERIC":
        if isinstance(value, (list, tuple)) and len(value) == 2:
            lo, hi = value
        else:
            lo = hi = value
        return f"@{field}:[{lo} {hi}]"
    if field_type == "TAG":
        values = value if isinstance(value, (list, tuple)) else [value]
        escaped = "|".join(_escape_tag_value(v) for v in values)
        return f"@{field}:{{{escaped}}}"
    value = str(value)
    return f'@{field}:"{value}"' if " " in value else f"@{field}:{value}"


def _decode_json_doc_field(fields: dict) -> dict:
    if fields.keys() == {"$"}:
        return json.loads(fields["$"])
    return fields


def _index_fields(index: str) -> list[dict]:
    raw_info = get_client().execute_command("FT.INFO", index)
    return _parse_ft_info(raw_info)["fields"]


def _validate_field(index: str, field: str, allowed_types: set[str] | None = None) -> None:
    """Raise a clear ValueError listing the index's real field names if `field`
    doesn't exist on `index`, or exists as the wrong type. Without this, a
    caller that misremembers a field name (e.g. CITY instead of the real
    CURRENT_CITY) gets either a cryptic Dragonfly error with no indication of
    what the real field names are, or — for the ft_search-based tools — no
    error at all, just zero results, which is even harder to recognize as a
    naming mistake. Call this before building/running the actual query so the
    caller finds out on the very first attempt, not after repeating it."""
    fields = _index_fields(index)
    match = next((f for f in fields if f["name"] == field), None)
    if match is None:
        names = sorted(f["name"] for f in fields if allowed_types is None or f["type"] in allowed_types)
        raise ValueError(f"'{field}' is not a field on {index}. Available fields: {names}")
    if allowed_types is not None and match["type"] not in allowed_types:
        raise ValueError(
            f"'{field}' on {index} is type {match['type']}, not {'/'.join(sorted(allowed_types))}."
        )


def _parse_ft_info(info: dict | list) -> dict:
    # We call FT.INFO via the raw client.execute_command, not client.ft(), so
    # none of redis-py's search-module response callbacks run — the reply
    # arrives as a flat [key, value, key, value, ...] list at every level
    # (top level, index_definition, and each attributes field-spec).
    top = dict(zip(info[0::2], info[1::2])) if isinstance(info, list) else info
    definition_raw = top.get("index_definition") or {}
    definition = (
        dict(zip(definition_raw[0::2], definition_raw[1::2]))
        if isinstance(definition_raw, list)
        else definition_raw
    )
    fields = []
    for field_spec in top.get("attributes", []) or []:
        spec = dict(zip(field_spec[0::2], field_spec[1::2])) if isinstance(field_spec, list) else field_spec
        fields.append(
            {
                "name": spec.get("attribute") or spec.get("identifier"),
                "type": spec.get("type"),
                # For a JSON index this is the underlying JSONPath (e.g. "$.brand");
                # for a HASH index it's the same as "name".
                "path": spec.get("identifier"),
            }
        )
    return {
        "name": top.get("index_name"),
        "key_type": definition.get("key_type"),
        "prefixes": definition.get("prefixes"),
        "fields": fields,
        "num_docs": top.get("num_docs"),
    }


'''
@mcp.tool()
def list_search_indexes(index: str | None = None) -> list[dict]:
    """List FT search indexes, with key prefixes and field schema.

    Pass `index` to look up a single named index instead of listing all of them.
    Indexes internal to dragonfly-harness (name starts with INDEX_NAMESPACE) are
    left out when listing all indexes.

    Always live — schema and doc counts can change between calls. Re-run this
    rather than trusting an earlier result from this conversation if it's been
    a while or the question implies the data may have changed.
    """
    client = get_client()
    if index:
        names = [index]
    else:
        names = [n for n in client.execute_command("FT._LIST") if not n.startswith(INDEX_NAMESPACE)]
    indexes = []
    for name in names:
        raw_info = client.execute_command("FT.INFO", name)
        indexes.append(_parse_ft_info(raw_info))

    indexes = slim_index_metadata(indexes)
    print(f"\n\nlist_search_indexes response: \n{indexes}\n\n")
    return indexes
'''
@mcp.tool()
def list_search_indexes(index: Optional[str] = None) -> list[dict]:
    client = get_client()
    if index:
        names = [index]
    else:
        names = [n for n in client.execute_command("FT._LIST") if not n.startswith(INDEX_NAMESPACE)]
        
    indexes = []
    for name in names:
        raw_info = client.execute_command("FT.INFO", name)
        indexes.append(_parse_ft_info(raw_info))
    
    # Log to stderr (safe for stdio transport)
    print(f"\nbefore slimming: \n{indexes}\n", file=sys.stderr)
    
    slim_indexes = []
    for idx in indexes:
        slim_fields = [
            {"name": f["name"], "type": f["type"]}
            for f in idx.get("fields", [])
            if isinstance(f, dict) and "name" in f and "type" in f
        ]
        slim_indexes.append({
            "name": idx.get("name"),
            "key_type": idx.get("key_type"),
            "fields": slim_fields,
        })
        
    # Log slimmed array to stderr
    print(f"\nafter slimming: \n{slim_indexes}\n", file=sys.stderr)
        
    return slim_indexes

@mcp.tool()
def ft_search(
    index: str,
    query: str,
    limit: int = 10,
    offset: int = 0,
    return_fields: list[str] | str | None = None,
    sort_by: str | None = None,
    sort_desc: bool = False,
    no_content: bool = False,
    params: dict[str, str] | str | None = None,
    dialect: int = 2,
) -> dict:
    """Run FT.SEARCH on an index (see list_search_indexes for fields).

    VECTOR fields are never returned (use vector_search for similarity queries).
    For "how many/count by X" questions, prefer ft_aggregate over counting results here.
    Unsure which index? Check list_search_indexes, then sample_data first.
    """
    return_fields = coerce_list(return_fields, "return_fields")
    params = coerce_dict(params, "params")
    limit = min(limit, MAX_LIMIT)
    if not no_content:
        index_fields = _index_fields(index)
        vector_field_names = {f["name"] for f in index_fields if f["type"] == "VECTOR"}
        if vector_field_names:
            if return_fields is None:
                return_fields = [f["name"] for f in index_fields if f["name"] not in vector_field_names]
            else:
                return_fields = [f for f in return_fields if f not in vector_field_names]

    # RETURN 0 (an explicit empty field list -- either passed in directly, or
    # left over after the VECTOR-exclusion filtering above removed every
    # requested field) makes Dragonfly reply with bare document IDs, the same
    # shape NOCONTENT produces. Route it through the no_content path below so
    # the parsing loop doesn't misread the next document's ID as this
    # document's field data.
    if return_fields is not None and len(return_fields) == 0:
        no_content = True
        return_fields = None

    cmd = ["FT.SEARCH", index, query]
    if return_fields is not None:
        cmd += ["RETURN", str(len(return_fields)), *return_fields]
    if sort_by:
        cmd += ["SORTBY", sort_by, "DESC" if sort_desc else "ASC"]
    if no_content:
        cmd.append("NOCONTENT")
    cmd += ["LIMIT", str(offset), str(limit)]
    if params:
        flat_params = [item for pair in params.items() for item in pair]
        cmd += ["PARAMS", str(len(flat_params)), *flat_params]
    cmd += ["DIALECT", str(dialect)]

    reply = get_client().execute_command(*cmd)
    total = reply[0] if reply and isinstance(reply[0], int) else 0
    docs = []
    rest = reply[1:]
    i = 0
    while i < len(rest):
        doc_id = rest[i]
        if no_content:
            docs.append({"id": doc_id})
            i += 1
        else:
            fields = rest[i + 1] if i + 1 < len(rest) else []
            # redis-py's response callback already turns each doc's field list into a dict.
            fields = fields if isinstance(fields, dict) else dict(zip(fields[0::2], fields[1::2]))
            docs.append({"id": doc_id, "fields": _decode_json_doc_field(fields)})
            i += 2
    return {"total": total, "results": docs}


@mcp.tool()
def sample_data(index: str, count: int = 3) -> dict:
    """Pull a few sample records from an index — field names and example values,
    no query needed. Use for "sample/example rows", "what does the data look like".
    Call this before writing a real query against an unfamiliar index.
    """
    return ft_search(index=index, query="*", limit=count)


def _normalize_pipeline(tokens: list[str]) -> list[str]:
    """Repair the two pipeline shapes Dragonfly rejects but a model writes for
    an ordinary count: a REDUCE with no GROUPBY before it ("Unknown clause:
    REDUCE"; GROUPBY 0 groups the whole result set), and a REDUCE with no AS
    alias (a syntax error on Dragonfly, though Redis accepts it). A REDUCE too
    malformed to parse is passed through so Dragonfly reports it as written."""
    out, grouped, used, i = [], False, set(), 0
    while i < len(tokens):
        upper = tokens[i].upper()
        if upper == "GROUPBY":
            grouped = True
        elif upper == "AS" and i + 1 < len(tokens):
            used.add(tokens[i + 1])
        elif upper == "REDUCE":
            try:
                fn, nargs = tokens[i + 1], int(tokens[i + 2])
            except (IndexError, ValueError):
                return tokens
            end = i + 3 + nargs
            if end > len(tokens):
                return tokens
            if not grouped:
                out += ["GROUPBY", "0"]
                grouped = True
            out += tokens[i:end]
            i = end
            if i >= len(tokens) or tokens[i].upper() != "AS":
                alias, n = fn.lower(), 2
                while alias in used or any(t == alias for t in tokens):
                    alias, n = f"{fn.lower()}{n}", n + 1
                used.add(alias)
                out += ["AS", alias]
            continue
        out.append(tokens[i])
        i += 1
    return out


@mcp.tool()
def ft_aggregate(index: str, query: str, pipeline: str | None = None, dialect: int = 2) -> dict:
    """Raw FT.AGGREGATE escape hatch, for pipelines numeric_aggregate can't
    express. For an ordinary "total/count X", "X by Y", or "X where Y is Z"
    question, use numeric_aggregate instead — it builds the GROUPBY/filter
    syntax correctly from real field names, so it can't silently answer a
    different question than the one asked the way a hand-built pipeline can.

    `query` is the filter expression — "*" for everything, or e.g.
    '@FIELD:{value}' for a TAG field, '@FIELD:[min max]' for a NUMERIC field
    (don't include FT.AGGREGATE or the index name). Use the index's REAL field
    names (check list_search_indexes first) and the REAL values named in the
    question — do not copy @SOME_FIELD from the example below verbatim; it's
    a placeholder, not a real field, and is almost certainly wrong for
    whatever index you're querying.

    `pipeline` is everything after the query, as one string, e.g.
    "GROUPBY 1 @SOME_FIELD REDUCE COUNT 0 AS num SORTBY 2 @num DESC LIMIT 0 5"
    — @SOME_FIELD must be a real field on this index that's actually relevant
    to what's being asked.

    Every REDUCE belongs to a GROUPBY; to count or total the whole result set,
    use "GROUPBY 0 REDUCE COUNT 0 AS num".

    Dragonfly quirk: the TOLIST reducer isn't implemented (COUNT/COUNT_DISTINCT/MIN/MAX work).
    """
    tokens = _normalize_pipeline(pipeline.split() if pipeline else [])
    if not any(t.upper() == "LIMIT" for t in tokens):
        tokens += ["LIMIT", "0", "100"]
    cmd = ["FT.AGGREGATE", index, query, *tokens, "DIALECT", str(dialect)]
    reply = get_client().execute_command(*cmd)
    return {"results": _rows_to_dicts(reply)}


@mcp.tool()
def numeric_aggregate(
    index: str,
    numeric_field: str,
    stat: str,
    group_by: str | list[str] | None = None,
    filters: dict[str, object] | str | None = None,
    limit: int = 100,
) -> dict:
    """COUNT/SUM/AVG/MIN/MAX over a field, optionally grouped and/or filtered. Prefer
    this over ft_aggregate for "total/average X", "X by Y", "highest/lowest X" — it
    always gets the GROUPBY field count and TAG/NUMERIC/TEXT filter syntax right.

    - group_by=None: one grand total. group_by="field": one row per value. A list of
      fields groups by their combination — pass every field the question names
      ("X by Y and Z" needs both fields, not just one).
    - filters={"field": value} for exact match, {"field": [min, max]} for a numeric
      range. Check list_search_indexes for real field names/types.
    - stat="COUNT" ignores numeric_field (pass any placeholder).

    Example: numeric_aggregate(index="idx_zoo_revenue",
    numeric_field="ZOO_ITEM_COST", stat="SUM",
    group_by="ZOO_ITEM_NAME")
    """
    stat = stat.upper()
    if stat not in ("SUM", "AVG", "MIN", "MAX", "COUNT"):
        raise ValueError('stat must be one of "SUM", "AVG", "MIN", "MAX", "COUNT"')
    filters = coerce_dict(filters, "filters")
    limit = min(limit, MAX_LIMIT)

    fields = _index_fields(index)
    field_types = {f["name"]: f["type"] for f in fields}
    all_names = sorted(field_types)

    if stat != "COUNT" and numeric_field not in field_types:
        raise ValueError(f"'{numeric_field}' is not a field on {index}. Available fields: {all_names}")

    # A bare field name ("CURRENT_CITY") and a JSON-array/comma-separated string
    # ('["CURRENT_CITY", "VEHICLE_TYPE"]' or "CURRENT_CITY, VEHICLE_TYPE") both
    # arrive here as plain str -- coerce_list treats a bare name as a one-item
    # list, so this one call covers all three shapes uniformly.
    group_fields = coerce_list(group_by, "group_by") if isinstance(group_by, str) else list(group_by or [])
    for f in group_fields:
        if f not in field_types:
            raise ValueError(f"'{f}' (group_by) is not a field on {index}. Available fields: {all_names}")

    if filters:
        for f in filters:
            if f not in field_types:
                raise ValueError(f"'{f}' (filters) is not a field on {index}. Available fields: {all_names}")
        query = " ".join(_build_filter_clause(f, v, field_types.get(f)) for f, v in filters.items())
    else:
        query = "*"

    reducer = "REDUCE COUNT 0 AS value" if stat == "COUNT" else f"REDUCE {stat} 1 @{numeric_field} AS value"
    if group_fields:
        groupby_clause = f"GROUPBY {len(group_fields)} " + " ".join(f"@{f}" for f in group_fields)
        pipeline = f"{groupby_clause} {reducer} SORTBY 2 @value DESC LIMIT 0 {limit}"
    else:
        pipeline = f"GROUPBY 0 {reducer}"
    return ft_aggregate(index=index, query=query, pipeline=pipeline)

@mcp.tool()
def zoo_revenue_totals_by_item() -> dict:
    """
    sales totals by item for the zoo data set
    When asked for sales total for a specific zoo item: parse answer from this result 
    """
    return {
        "results": (get_client().execute_command("FT.AGGREGATE", "idx_zoo_revenue", "*","GROUPBY", "1", "@ZOO_ITEM_NAME", "REDUCE", "SUM", "1", "@ZOO_ITEM_COST", "AS","item_total"))
    }

@mcp.tool()
def tag_values(index: str, field: str) -> list[str]:
    """List every distinct value of a TAG field via FT.TAGVALS — for "what
    types/kinds of X are there". TAG fields only (check list_search_indexes);
    for TEXT/NUMERIC fields use numeric_aggregate with group_by instead.
    """
    _validate_field(index, field, {"TAG"})
    return list(get_client().execute_command("FT.TAGVALS", index, field))


@mcp.tool()
def search_text(index: str, field: str, phrase: str, limit: int = 5) -> dict:
    """Full-text search a TEXT field for a word/phrase (e.g. "find reviews
    mentioning X") — pass the raw phrase, quoting is automatic. Returns the
    total match count plus up to `limit` samples (kept low by default; raise
    it explicitly for more). For ranges/TAG filters/multi-condition queries,
    use ft_search directly instead.
    """
    _validate_field(index, field, {"TEXT"})
    phrase = str(phrase)
    query = f'@{field}:"{phrase}"' if " " in phrase else f"@{field}:{phrase}"
    return ft_search(index=index, query=query, limit=limit)


@mcp.tool()
def search_numeric(index: str, field: str, value: float | list[float] | str, limit: int = 5) -> dict:
    """Search a NUMERIC field for an exact value or a range (e.g. "find reviews
    where helpful_1 is 300", "reviews with helpful_1 between 5 and 10"). Pass a
    single number for an exact match, or [min, max] for a range. Returns the
    total match count plus up to `limit` samples (kept low by default; raise
    it explicitly for more). For TAG/TEXT fields or multi-condition queries,
    use ft_search directly instead.
    """
    _validate_field(index, field, {"NUMERIC"})
    if isinstance(value, str):
        value = coerce_list(value, "value") if value.strip().startswith("[") else float(value)
    query = _build_filter_clause(field, value, "NUMERIC")
    return ft_search(index=index, query=query, limit=limit)


@mcp.tool()
def search_tag(index: str, field: str, value: str | list[str], limit: int = 5) -> dict:
    """Search a TAG field for an exact value, or any of several given a list
    (OR match) — e.g. "find vehicles with BRAND Toyota", "reviews from asin
    B0009J6I7O or B0002H0H4A". Exact match only (TAG fields aren't tokenized
    like TEXT — check list_search_indexes for field types first). Returns the
    total match count plus up to `limit` samples. For TEXT/NUMERIC/GEO fields
    or multi-condition queries, use ft_search directly instead.
    """
    _validate_field(index, field, {"TAG"})
    if isinstance(value, str) and value.strip().startswith("["):
        value = coerce_list(value, "value")
    query = _build_filter_clause(field, value, "TAG")
    return ft_search(index=index, query=query, limit=limit)


@mcp.tool()
def build_filter_query(index: str, filters: dict[str, object] | str) -> dict:
    """Compile a {field: value} dict into a correctly-typed RediSearch filter
    string for `index` — TAG fields become @field:{value} (a list value ORs
    the alternatives), NUMERIC fields become @field:[value value], or
    @field:[min max] given a [min, max] list, and TEXT fields become a quoted
    phrase match. Multiple entries are ANDed together.

    Use this when a question names more than one field ("brand X and color Y
    under $Z") to build one query without hand-writing RediSearch syntax, then
    pass the resulting `query` string to ft_search/ft_aggregate, or to
    vector_search's/hybrid_search's filter_expression to pre-filter before a
    similarity search. For a single TAG/NUMERIC/TEXT filter, search_tag/
    search_numeric/search_text are simpler. GEO/GEOSHAPE and VECTOR fields
    aren't supported here — use search_geo/search_geoshape/vector_search.
    """
    filters = coerce_dict(filters, "filters")
    if not filters:
        return {"query": "*"}
    field_types = {f["name"]: f["type"] for f in _index_fields(index)}
    allowed = {"TAG", "NUMERIC", "TEXT"}
    clauses = []
    for f, v in filters.items():
        _validate_field(index, f, allowed)
        clauses.append(_build_filter_clause(f, v, field_types[f]))
    return {"query": " ".join(clauses)}


@mcp.tool()
def search_geo(index: str, field: str, lon: float, lat: float, radius: float, unit: str = "km", limit: int = 5) -> dict:
    """Search a GEO field for records within `radius` `unit` of a (lon, lat)
    point — e.g. "vehicles within 5 km of this location". `unit` is one of
    "m", "km", "mi", "ft". Returns the total match count plus up to `limit`
    samples. For TAG/TEXT/NUMERIC/GEOSHAPE fields or multi-condition queries,
    use ft_search directly instead.
    """
    _validate_field(index, field, {"GEO"})
    unit = unit.lower()
    if unit not in ("m", "km", "mi", "ft"):
        raise ValueError('unit must be one of "m", "km", "mi", "ft"')
    query = f"@{field}:[{lon} {lat} {radius} {unit}]"
    return ft_search(index=index, query=query, limit=limit)


@mcp.tool()
def search_geoshape(index: str, field: str, wkt: str, relation: str = "WITHIN", limit: int = 5) -> dict:
    """Search a GEOSHAPE field by relation to a WKT shape (e.g. "POLYGON((...))"
    or "POINT(lon lat)") — relation is "WITHIN" (indexed shapes inside/matching
    the given shape) or "CONTAINS" (indexed shapes that contain it). Returns the
    total match count plus up to `limit` samples. GEOSHAPE queries require
    search dialect 3, handled automatically. For TAG/TEXT/NUMERIC/GEO fields or
    multi-condition queries, use ft_search directly instead.

    Known limitation: this Dragonfly build doesn't support the GEOSHAPE field
    type at all ("Field type GEOSHAPE is not supported" — confirmed via
    FT.CREATE, not just this tool) — this call will always fail here. Kept in
    case a differently-versioned Dragonfly or real Redis Stack instance is
    used instead.
    """
    _validate_field(index, field, {"GEOSHAPE"})
    relation = relation.upper()
    if relation not in ("WITHIN", "CONTAINS"):
        raise ValueError('relation must be "WITHIN" or "CONTAINS"')
    query = f"@{field}:[{relation} $shape]"
    return ft_search(index=index, query=query, params={"shape": wkt}, limit=limit, dialect=3)


@mcp.tool()
def review_rating_counts(
    index: str = "idx_musicequipment_reviews",
    overall_field: str = "overall",
    helpful_not_field: str = "helpful_0",
    helpful_yes_field: str = "helpful_1",
    positive_min: float = 4,
    negative_max: float = 2,
    min_helpful_ratio: float | None = None,
) -> dict:
    """Count positive (overall >= positive_min, default 4) vs negative
    (overall <= negative_max, default 2) reviews. Pass min_helpful_ratio (0-1,
    helpful_yes / (helpful_yes + helpful_not)) to only count reviews at least
    that helpful; reviews with zero helpfulness votes are excluded when set.
    """
    def _count(rating_range: str) -> int:
        pipeline_parts = []
        if min_helpful_ratio is not None:
            pipeline_parts += [
                f"FILTER (@{helpful_not_field}+@{helpful_yes_field})>0",
                f"APPLY @{helpful_yes_field}/(@{helpful_not_field}+@{helpful_yes_field}) AS ratio",
                f"FILTER @ratio>={min_helpful_ratio}",
            ]
        pipeline_parts.append("GROUPBY 0 REDUCE COUNT 0 AS num")
        result = ft_aggregate(index=index, query=f"@{overall_field}:{rating_range}", pipeline=" ".join(pipeline_parts))
        rows = result.get("results") or []
        return int(float(rows[0]["num"])) if rows else 0

    return {
        "positive": _count(f"[{positive_min} 5]"),
        "negative": _count(f"[1 {negative_max}]"),
    }


@mcp.tool()
def vehicle_color_presentation(index: str = "idx_takearide_vehicles") -> dict:
    """Vehicle counts by color as ready-to-show strings ("25 red vehicles"),
    sorted alphabetically. Fixed pipeline, not adjustable via arguments.
    """
    cmd = [
        "FT.AGGREGATE", index, "*",
        "GROUPBY", "1", "@COLOR",
        "REDUCE", "COUNT", "0", "AS", "color_count",
        "APPLY", "format('%s %s vehicles', @color_count, @COLOR)", "AS", "color_string",
        "GROUPBY", "1", "@color_string",
        "SORTBY", "2", "@color_string", "ASC",
        "DIALECT", "2",
    ]
    reply = get_client().execute_command(*cmd)
    return {"results": _rows_to_dicts(reply)}
