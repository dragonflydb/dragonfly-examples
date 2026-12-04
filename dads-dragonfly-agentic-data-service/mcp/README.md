# dfly-mcp

MCP server exposing DragonflyDB data-type operations (JSON, search) plus a raw command escape hatch, over stdio.

Run directly:

    uv run dfly-mcp

Connection settings are read from `DRAGONFLY_*` environment variables (see
`src/dfly_mcp/config.py`).

### TLS

Set `DRAGONFLY_SSL=true` to connect over TLS. Self-signed certs (the common
case for local/dev Dragonfly instances) work out of the box; to verify
against a CA instead, set `DRAGONFLY_SSL_CERT_REQS=required` and point
`DRAGONFLY_SSL_CA_CERTS` at the CA bundle.

## Vector / semantic search

`vector_search` embeds free text and runs a KNN query against a vector index,
for "find things like this" queries that plain `ft_search` (keyword match)
would miss. It uses the same embedding model as the conversational agent and
semantic cache (redisvl's `HFTextVectorizer`, default
`sentence-transformers/all-mpnet-base-v2`) — set `EMBEDDING_MODEL` to match if
those components have been configured with a different model, otherwise the
vectors won't be comparable.

## Hybrid search

`hybrid_search` fuses full-text relevance and vector similarity in one Dragonfly `FT.HYBRID`
call (v1.39+), for questions that mix keyword and semantic intent ("wireless keyboard reviews
like this one") where `ft_search` alone misses paraphrases and `vector_search` alone ignores
exact terms.

**`VSIM`'s clause is not the same grammar as `FT.SEARCH`'s KNN syntax.** `FT.SEARCH` embeds a
KNN clause inside its single query-string argument: `(*)=>[KNN n @field $vec]`. `FT.HYBRID` is a
different command with its own `VSIM` sub-clause, which takes a bare field reference and the
bound parameter name as two separate tokens: `VSIM @field $param`. Passing the `FT.SEARCH`-style
bracket expression to `VSIM` raises `VSIM field must start with @` — verified against Dragonfly
1.39.0; this bit a prior version of this tool, which had adapted `vector_search`'s own working
KNN-bracket pattern by analogy without noticing `FT.HYBRID` needed a different shape. The
working form matches `conversational-agent/hybrid.py`'s own `FT.HYBRID` call.

**`FT.HYBRID`'s reply shape depends on the client's redis-py version, not just the Dragonfly
build.** Under this package's venv (redis-py 7.4.1), the reply comes back as a flat,
alternating-key-value list (`["total_results", N, "results", [...], "warnings", [...], ...]`) —
the same shape `conversational-agent/hybrid.py`'s own parser expects, because that process pins
`protocol=2`. Under a connection pinned to `protocol=3` (or a different redis-py major with a
different default), the same command returns a native dict instead. `hybrid_search` here parses
either shape rather than assuming one, since this repo already runs two different redis-py
majors across its two venvs (`mcp/.venv` vs `conversational-agent/venv`) and that difference
alone was enough to change which shape came back in testing.

## Ad-hoc multi-field filters

`build_filter_query` compiles a `{field: value}` dict into a correctly-typed
RediSearch filter string for any index (TAG/NUMERIC/TEXT, ANDed together;
list values OR for TAG, `[min, max]` ranges for NUMERIC) — for questions that
name more than one field, without hand-writing RediSearch syntax. Feed the
resulting `query` into `ft_search`/`ft_aggregate`, or into `vector_search`'s
/ `hybrid_search`'s `filter_expression` to pre-filter before a similarity
search.

## Cross-index joins

`find_join_candidates` / `build_join_index` precompute a bridge index for
joining two indexes on a shared field, since Dragonfly has no native JOIN. See
[JOIN_WORKFLOW.md](JOIN_WORKFLOW.md) for the workflow and a worked example.
