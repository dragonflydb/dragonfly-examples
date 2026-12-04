# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Importing this package registers every tool with the shared FastMCP instance."""

#from . import hashes, json_doc, keys, lists, raw, search, sets, strings, topk, vector, zsets

from . import raw, search, vector, embeddings, lua, join, help, sql

_all__ = [
    "search",
    "sample_data",
    "list_search_indexes",
    "numeric_aggregate",
    "zoo_revenue_totals_by_item",
    "tag_values",
    "search_text",
    "search_numeric",
    "search_tag",
    "search_geo",
    "search_geoshape",
    "review_rating_counts",
    "vehicle_color_presentation",
    "vector",
    "hybrid_search",
    "create_embeddings",
    "run_readonly_lua",
    "find_join_candidates",
    "build_join_index",
    "query_via_join",
    "sql_query",
    "sql_write",
    "raw",
    "help",
    "doc",
]

''' ### This is a comment: Removing most of the tools to simplify the context:
former tools listed included:
__all__ = [
    "strings",
    "hashes",
    "lists",
    "sets",
    "zsets",
    "json_doc",
    "keys",
    "search",
    "vector",
    "raw",
    "topk",
]
'''
