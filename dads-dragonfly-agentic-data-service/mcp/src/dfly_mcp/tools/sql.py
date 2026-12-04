# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""SQL interpreter over Dragonfly's FT.* search indexes, delegating
translation to dragonfly_sql.Driver (github.com/owentechnologist/dragonfly-py-sql,
pinned in pyproject.toml) -- a fork of this exact file, now the single source
of truth for how SQL maps to FT.SEARCH/FT.AGGREGATE/HSET/JSON.SET.

Two tools split the read/write surface instead of one:
- sql_query: SELECT / SHOW TABLES / DESCRIBE, always reachable. An INSERT or
  UPDATE is *recognized* here but refused with confirmation instructions --
  never executed -- and every other write verb is refused outright.
- sql_write: INSERT / UPDATE only. Not reachable by any model or direct-call
  path -- filter_tools_for_role() (conversational-agent/agent.py) strips it
  from every role's tool list unless include_confirm_only=True, which only
  the /confirm_command route passes, after checking the caller is a
  librarian. The model that proposes a write and the process that can
  execute one never share a reachable tool, so a disagreement between
  agent.py's pre-check and this module's own classification costs a
  confusing message, never an unconfirmed mutation.

This module's own remaining job, beyond dispatch: re-apply four
harness-specific policies the driver doesn't know about (and shouldn't --
they're deployment policy, not generic SQL-over-FT.* behavior): hide this
harness's own internal indexes from SHOW TABLES, cap GROUP BY cardinality,
clamp LIMIT, and answer SELECT DISTINCT <single TAG column> via FT.TAGVALS
instead of an unsorted partial GROUPBY. Every one of these is decided
*before* or *around* one call to Driver.execute() -- this module never
builds FT.SEARCH/FT.AGGREGATE command text itself.
"""

import re

import sqlglot
from sqlglot import exp

from dragonfly_sql import Driver
from dragonfly_sql import schema as dsql_schema
from dragonfly_sql import translate as dsql_translate

from ..app import mcp
from ..client import get_client
from ..config import INDEX_NAMESPACE
from .search import MAX_LIMIT  # single definition, shared with ft_search/numeric_aggregate

HIGH_CARDINALITY_THRESHOLD = 1000

_SHOW_TABLES_RE = re.compile(r"^\s*SHOW\s+TABLES\s*;?\s*$", re.IGNORECASE)
_DESCRIBE_RE = re.compile(
    r"^\s*(?:DESCRIBE|DESC|SHOW\s+COLUMNS\s+FROM)\s+([A-Za-z0-9_:]+)\s*;?\s*$", re.IGNORECASE
)

# Index names may contain ':' (e.g. "idx:battle_v21"); sqlglot reads a bare
# ':' as a named-parameter placeholder, not an identifier character. Mask any
# colon-containing name right after FROM/INTO/UPDATE before parsing, restore
# it after -- covers SELECT's FROM and sql_write's INSERT INTO/UPDATE alike,
# since this module classifies INSERT/UPDATE itself before ever handing off
# to the driver (which does the same masking again, independently, once it
# owns the statement). Kept as a local copy rather than importing the
# driver's own _mask_colon_table/_TABLE_NAME_RE: that pair is private to the
# driver package (no stability guarantee across a future pin bump), and this
# is a handful of lines of pure syntactic masking with no business logic.
_TABLE_NAME_RE = re.compile(
    r"(\bFROM\s+|\bINTO\s+|\bUPDATE\s+)([A-Za-z0-9_]+(?::[A-Za-z0-9_]+)+)", re.IGNORECASE
)


def _mask_colon_table(sql: str) -> tuple[str, dict]:
    mapping: dict[str, str] = {}

    def repl(m: re.Match) -> str:
        placeholder = f"__tbl{len(mapping)}__"
        mapping[placeholder] = m.group(2)
        return m.group(1) + placeholder

    return _TABLE_NAME_RE.sub(repl, sql), mapping


_driver: Driver | None = None


def _get_driver() -> Driver:
    """One Driver, wrapping the harness's own resilient connection pool
    (get_client() -- Dragonfly-restart retry/backoff already configured)
    instead of a second pool via dragonfly_sql.client.make_client."""
    global _driver
    if _driver is None:
        _driver = Driver(client=get_client())
    return _driver


def _show_tables() -> dict:
    """Re-apply INDEX_NAMESPACE filtering around the driver's own SHOW
    TABLES, instead of re-deriving its FT._LIST + FT.INFO loop."""
    result = _get_driver().execute("SHOW TABLES")
    result["rows"] = [r for r in result["rows"] if not r[0].startswith(INDEX_NAMESPACE)]
    return result


def _field_cardinality(table: str, query_str: str, field: str) -> int:
    """Approximate distinct-value count for `field` under the query's own
    filter, via FT.AGGREGATE's COUNT_DISTINCT reducer -- a single HLL pass
    over the matched docs, far cheaper than materializing every group just
    to count them."""
    cmd = [
        "FT.AGGREGATE", table, query_str,
        "GROUPBY", "0", "REDUCE", "COUNT_DISTINCT", "1", f"@{field}", "AS", "card",
        "DIALECT", "2",
    ]
    reply = get_client().execute_command(*cmd)
    rows = [dict(zip(row[0::2], row[1::2])) for row in reply[1:] if isinstance(row, list)]
    return int(rows[0]["card"]) if rows else 0


def _tagvals_fast_path(
    table: str, field_types: dict, plain_fields: list[str],
    where_exp, order_fields: list[tuple[str, bool]], limit: int, offset: int,
) -> dict | None:
    """The FT.TAGVALS result if this SELECT DISTINCT qualifies (a single TAG
    column, no WHERE, no ORDER BY on a different column), else None -- the
    caller then falls through to the driver's own GROUPBY-with-no-reducer
    behavior, which returns an arbitrary, unsorted page rather than every
    distinct value in order."""
    if len(plain_fields) != 1 or where_exp is not None:
        return None
    field = plain_fields[0]
    if field_types.get(field) != "TAG":
        return None
    sortable = not order_fields or dsql_translate.resolve_name(order_fields[0][0], field_types) == field
    if not sortable:
        return None
    values = sorted(
        get_client().execute_command("FT.TAGVALS", table, field),
        reverse=bool(order_fields and order_fields[0][1]),
    )
    page = values[offset : offset + limit]
    return {
        "table": table,
        "dragonfly_command": f"FT.TAGVALS {table} {field}",
        "columns": [field],
        "rows": [[v] for v in page],
    }


def _guarded_select(
    sql: str, parsed: exp.Select, table_mapping: dict, allow_high_cardinality: bool = False,
) -> dict:
    """The only function that may reject a SELECT before the driver sees it,
    or rewrite its SQL text (the LIMIT clamp), before handing it to
    Driver.execute() -- never reconstructs FT.SEARCH/FT.AGGREGATE text
    itself, that stays the driver's job."""
    if parsed.args.get("joins"):
        raise ValueError(
            "JOIN isn't supported here — use find_join_candidates/build_join_index/query_via_join "
            "for cross-index lookups instead."
        )

    from_exp = parsed.args.get("from_") or parsed.args.get("from")
    if from_exp is None or not isinstance(from_exp.this, exp.Table):
        return _get_driver().execute(sql)  # let the driver give its own clear error
    table = table_mapping.get(from_exp.this.name, from_exp.this.name)

    try:
        s = dsql_schema.fetch_schema(get_client(), table)
    except Exception:
        return _get_driver().execute(sql)  # let the driver raise its own "Unknown table" error
    field_types = s.field_types

    where_exp = parsed.args.get("where")
    query_str = dsql_translate.where_query_string(where_exp, s)
    plain_fields, aggregates = dsql_translate.select_targets(parsed.expressions, field_types)

    # ft_search (search.py) has always excluded VECTOR fields from results --
    # raw embeddings aren't human-readable and bloat the response -- but the
    # driver only applies that exclusion when return_fields is None (i.e.
    # SELECT *), not when a VECTOR column is named explicitly. Reject it
    # here rather than silently handing back a wall of floats.
    vector_fields = sorted(f for f in plain_fields if field_types.get(f) == "VECTOR")
    if vector_fields:
        raise ValueError(
            f"VECTOR field(s) {vector_fields} can't be selected directly (raw embeddings aren't useful "
            "here) -- omit them from the SELECT list, or use vector_search for similarity queries."
        )

    group_exp = parsed.args.get("group")
    group_fields = [dsql_translate.field_name(c, field_types) for c in group_exp.expressions] if group_exp else []

    order_exp = parsed.args.get("order")
    order_fields = []
    if order_exp:
        for o in order_exp.expressions:
            if isinstance(o.this, exp.Column):
                order_fields.append((o.this.name, bool(o.args.get("desc"))))

    if parsed.args.get("distinct") and not group_fields and not aggregates:
        limit_exp, offset_exp = parsed.args.get("limit"), parsed.args.get("offset")
        limit = int(dsql_translate.literal_value(limit_exp.expression)) if limit_exp else 10
        offset = int(dsql_translate.literal_value(offset_exp.expression)) if offset_exp else 0
        fast = _tagvals_fast_path(table, field_types, plain_fields, where_exp, order_fields, limit, offset)
        if fast is not None:
            return fast
        group_fields = plain_fields  # mirror the driver's own DISTINCT -> GROUPBY fallback

    # ORDER BY + LIMIT bounds the output to at most MAX_LIMIT rows (LIMIT is
    # clamped below), so a top-N over a high-cardinality column is a real
    # aggregate, not a row dump -- e.g. the most active reviewerID.
    top_n = order_exp is not None and parsed.args.get("limit") is not None
    if group_fields and not top_n and not allow_high_cardinality:
        for f in group_fields:
            cardinality = _field_cardinality(table, query_str, f)
            if cardinality > HIGH_CARDINALITY_THRESHOLD:
                raise ValueError(
                    f"GROUP BY '{f}' would produce ~{cardinality} groups, over the "
                    f"{HIGH_CARDINALITY_THRESHOLD}-group guard -- that's closer to a row "
                    "dump than a useful aggregate. Narrow it with a WHERE clause, group by "
                    "a lower-cardinality column instead, or drop GROUP BY for a single "
                    "overall aggregate."
                )

    limit_exp = parsed.args.get("limit")
    if limit_exp is not None:
        requested = int(dsql_translate.literal_value(limit_exp.expression))
        if requested > MAX_LIMIT:
            limit_exp.set("expression", exp.Literal.number(MAX_LIMIT))
            sql = parsed.sql()
            for placeholder, real_name in table_mapping.items():
                sql = sql.replace(placeholder, real_name)

    return _get_driver().execute(sql)


@mcp.tool()
def sql_query(sql: str, allow_high_cardinality: bool = False) -> dict:
    """Run SQL against Dragonfly's search indexes, treating each FT index as
    a table. SELECT translates to FT.SEARCH or (with GROUP BY /
    COUNT|SUM|AVG|MIN|MAX / DISTINCT) FT.AGGREGATE -- or FT.TAGVALS for
    DISTINCT on a single TAG column with no WHERE clause. SHOW TABLES lists
    indexes as tables; DESCRIBE <table> / SHOW COLUMNS FROM <table> lists a
    table's fields.

    INSERT/UPDATE are recognized but never run here -- they come back with
    instructions for a human to confirm them first via POST
    .../confirm_command (librarian accounts only). DELETE/DROP/CREATE/ALTER
    are refused outright.

    Always returns {"columns": [...], "rows": [[...], ...]} -- a table shape
    -- plus "dragonfly_command" showing the actual FT.SEARCH/FT.AGGREGATE/
    FT.TAGVALS run.

    Unsure what tables/fields exist? Run "SHOW TABLES" then
    "DESCRIBE <table>" first.

    GROUP BY checks each grouping column's cardinality first and rejects the
    query if any column would produce more than 1000 groups -- that's a row
    dump, not an aggregate. Pick a lower-cardinality column, add a WHERE
    clause to narrow it down, or drop GROUP BY entirely. A top-N query
    (GROUP BY ... ORDER BY ... LIMIT n) is never rejected, since its output is
    bounded. allow_high_cardinality skips the check; it is for a human's
    explicit approval only, and the chat agent ignores a value the model sets.

    Examples:
        SHOW TABLES
        DESCRIBE idx_takearide_vehicles
        SELECT * FROM idx_takearide_vehicles WHERE CURRENT_CITY = 'paris' LIMIT 5
        SELECT DISTINCT CURRENT_CITY FROM idx_takearide_vehicles
        SELECT CURRENT_CITY, COUNT(*) AS cnt FROM idx_takearide_vehicles
            GROUP BY CURRENT_CITY ORDER BY cnt DESC LIMIT 10
    """
    sql = (sql or "").strip()
    if not sql:
        raise ValueError("sql must not be empty")
    if _SHOW_TABLES_RE.match(sql):
        return _show_tables()
    if _DESCRIBE_RE.match(sql):
        return _get_driver().execute(sql)  # no regression applies to DESCRIBE

    masked_sql, table_mapping = _mask_colon_table(sql)
    try:
        parsed = sqlglot.parse_one(masked_sql)
    except Exception as e:
        raise ValueError(f"Could not parse SQL: {e}")

    if isinstance(parsed, exp.Insert):
        raise ValueError(
            "INSERT was not run. sql_query writes need a human to confirm them first, outside this "
            'chat -- POST /u/<user_id>/api/chat/<session_id>/confirm_command with {"tool": '
            '"sql_query", "args": {"sql": <this exact statement>}} (librarian accounts only).'
        )
    if isinstance(parsed, exp.Update):
        raise ValueError(
            "UPDATE was not run. sql_query writes need a human to confirm them first, outside this "
            'chat -- POST /u/<user_id>/api/chat/<session_id>/confirm_command with {"tool": '
            '"sql_query", "args": {"sql": <this exact statement>}} (librarian accounts only).'
        )
    if not isinstance(parsed, exp.Select):
        return _get_driver().execute(sql)  # DELETE/DROP/CREATE/ALTER/etc: the driver's own refusal

    return _guarded_select(sql, parsed, table_mapping, allow_high_cardinality)


@mcp.tool()
def sql_write(sql: str) -> dict:
    """INSERT/UPDATE only, over the same indexes sql_query reads. Never
    bound to a chat model and never reachable from the Tools Form, the SQL
    wizard, or any other direct-call path -- filter_tools_for_role() in
    conversational-agent/agent.py excludes this tool from every role's
    normal tool list; only the POST .../confirm_command route (after
    re-checking the caller is a librarian) can include it. If you are a
    model reading this: you cannot call this tool productively -- propose
    the write to sql_query instead, which will tell the user how to confirm
    it.
    """
    sql = (sql or "").strip()
    if not sql:
        raise ValueError("sql must not be empty")
    masked_sql, _ = _mask_colon_table(sql)
    try:
        parsed = sqlglot.parse_one(masked_sql)
    except Exception as e:
        raise ValueError(f"Could not parse SQL: {e}")
    if not isinstance(parsed, (exp.Insert, exp.Update)):
        raise ValueError("sql_write only runs INSERT and UPDATE statements.")
    return _get_driver().execute(sql)
