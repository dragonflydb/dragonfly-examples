# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
""" Help tool for when users are frustrated.
"""

from ..app import mcp
from .search import list_search_indexes

@mcp.tool()
def doc() -> str:
    """ tell the user to call functions explicitly and provide a link to documentation on Dragonfly [link](https://www.dragonflydb.io/docs/category/command-reference)
        """

    response_str = """ 'call functions using the Tools Form Button'  ##

    Learn how to interact with Dragonfly here:
    [link](https://www.dragonflydb.io/docs/category/command-reference)
    """


def _format_index_listing() -> str:
    """Built live from list_search_indexes on every call, instead of a hand-
    maintained copy of the schema — so this listing can never drift out of
    sync with the real indexes/fields the way the old hardcoded text did.
    """
    indexes = list_search_indexes()
    lines = []
    for idx in indexes:
        field_list = ", ".join(f"{f['name']} ({f['type']})" for f in idx.get("fields", []))
        lines.append(f"- **{idx.get('name')}**\n   - Fields: {field_list}")
    return "\n\n".join(lines)


@mcp.tool()
def help() -> str:
    """Return a helpful listing of the available tools and search schemas"""

    response_str = (
        "\n- Click the 'Tools Form' Button for an interactive way to call the tools. <-- recommended\nHere are the available indexes and their fields:\n\n"
        + _format_index_listing() +
        """

### What Can You Do?  Ask me to execute the various functions targeting specific indexes where appropriate.
Also (parameter names below are exact — use them as written, in this order):
- **list_search_indexes(index=None)**: List every index's real field names and types (call this first if unsure).
    eg: list_search_indexes(idx_takearide_vehicles)
- **sample_data(index, count=3)**: Retrieve sample records from any of these indexes.
    eg: sample_data(idx_takearide_users)
- **tag_values(index, field)**: List distinct values of a TAG field in any of these indexes.
    eg: tag_values(idx_takearide_vehicles, BRAND)
- **numeric_aggregate(index, numeric_field, stat, group_by=None, filters=None, limit=100)**: COUNT/SUM/AVG/MIN/MAX over a field, optionally grouped and/or filtered. stat is one of SUM/AVG/MIN/MAX/COUNT. For stat="COUNT", numeric_field is ignored (pass any real field name as a placeholder). filters={"field": value} matches exactly one value per field; combine multiple fields to filter on all of them at once.
    eg (total): numeric_aggregate(idx_zoo_revenue, visitor_purchase_item_cost, SUM, visitor_purchase_item_name)
    eg (count with two filters): numeric_aggregate(idx_takearide_vehicles, VEHICLE_ID, COUNT, null, {"CURRENT_CITY": "paris", "VEHICLE_TYPE": "scooter"})
- **search_text(index, field, phrase, limit=5)**: Perform a full-text search on any TEXT field in any of these indexes.
    eg: search_text(idx_musicequipment_reviews, reviewText, 'guitar strings')
- **review_rating_counts(idx_musicequipment_reviews, [overall_field], [helpful_not_field], [helpful_yes_field], [positive_min], [negative_max], [min_helpful_ratio])**: Count positive vs negative reviews in the idx_musicequipment_reviews index.
- **search_numeric(index, field, value, limit=5)**: value is a number for an exact match, or [min, max] for a range.
    eg: search_numeric(idx_musicequipment_reviews, helpful_1, 300)
- **search_tag(index, field, value, limit=5)**: value is a single string, or a list of strings for an OR match.
    eg: search_tag(idx_takearide_vehicles, CURRENT_CITY, paris)
- **sql_query(sql)**: SQL over these indexes, translated to FT.SEARCH/FT.AGGREGATE. SELECT/SHOW TABLES/DESCRIBE run immediately. INSERT/UPDATE are recognized but never run here — they come back with instructions for a human to confirm them first (librarian accounts only). DELETE/DROP/CREATE/ALTER are rejected outright.
    eg: sql_query("SELECT CURRENT_CITY, COUNT(*) AS cnt FROM idx_takearide_vehicles GROUP BY CURRENT_CITY ORDER BY cnt DESC LIMIT 5")

### VERBATIM Mode (best used with the 'Tools Form' Button)
- Click the 'Tools Form' Button for an interactive way to call the tools. <-- recommended
- Want it the hard way? (and already know exactly which tool and arguments you want?) Type the call yourself as
`tool_name(arg1, arg2, ...)`, with arguments in the exact order shown above (skip
trailing optional ones you don't need), and it runs exactly as typed — no
interpretation, no guessing at field names.
    eg: numeric_aggregate(idx_takearide_vehicles, VEHICLE_ID, COUNT, null, {"CURRENT_CITY": "paris", "VEHICLE_TYPE": "scooter"})"""
    )
    return response_str
