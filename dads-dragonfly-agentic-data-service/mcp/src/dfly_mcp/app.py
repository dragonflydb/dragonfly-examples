# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Shared FastMCP server instance that tool modules register against."""

from fastmcp import FastMCP

mcp = FastMCP(

    name="dfly-data-layer",
    instructions=(
        "READ/Query access to a Dragonfly (REDIS) instance: RediSearch-style FT.SEARCH / "
        "FT.AGGREGATE queries, semantic vector_search, "
        "When a question might be answerable via search, don't guess the index: call "
        "list_search_indexes first to see what's available, pick the most likely match "
        "by name/fields, use tag_values to list the distinct entities, if needed or error:"
        " then run sample_data on it to pull a few sample records (or "
        "ft_search / vector_search with limit=1 for just one"
        "\n\n — vector_search is for "
        "semantic similarity, when the query is about meaning, not exact keywords)."
        "Top-K topk_query function is authorized once the topk key name is found: (find topk keys by using the raw tool with SCAN ).\n\n"
        "sql_query lets read-only SQL (SELECT / SHOW TABLES / DESCRIBE) be run directly against these "
        "indexes as if they were tables -- it translates the SQL into FT.SEARCH/FT.AGGREGATE under the "
        "hood. INSERT/UPDATE/DELETE are rejected; there is no write path.\n\n"
    )
)
