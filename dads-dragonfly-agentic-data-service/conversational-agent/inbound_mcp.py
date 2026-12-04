# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Inbound MCP server: exposes this harness's LangGraph agent over stdio so an
external agent (Claude Code, Claude Desktop) can consult it the way a human uses
the chat UI. Faces the opposite direction from mcp/src/dfly_mcp, which is this
app's outbound client onto Dragonfly.
"""

import argparse
import asyncio
import json
import os
import sys
import threading
import time

# Unconditional, and before any other import: this process's stdout carries
# the MCP JSON-RPC stream itself, so agent.py's TOOL_CALL_STDOUT_LOG-gated
# debug prints (there are about a dozen call sites) would corrupt the session
# the moment tool_mode=True triggers one. launch.sh exports this as "true" for
# the other three entry points -- a plain default wouldn't help here, since an
# inherited "true" from that same shell/environment would already be set
# before this line runs. settings.py reads the env var at import time, so this
# has to land before `from agent import ...` pulls settings in transitively.
os.environ["TOOL_CALL_STDOUT_LOG"] = "false"

import redis.asyncio as aioredis
from fastmcp import FastMCP
from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI
from redisvl.utils.vectorize import HFTextVectorizer

import choreo
from agent import (
    RESILIENT_CONNECTION_ARGS,
    _configure_dfly_mcp,
    _get_dfly_tools,
    _search_domain_facts,
    build_graph,
    build_semantic_cache,
    count_op,
    filter_tools_for_role,
    get_dataset_descriptions,
    load_session_datasets,
    open_memory,
    save_session_datasets,
    verify_api_key,
)
from settings import (
    CACHE_DISTANCE_THRESHOLD,
    DECISION_KEY_PREFIX,
    EMBEDDING_MODEL,
    INDEX_NAMESPACE,
    LLM_TEMPERATURE_CHAT,
    SESSION_TTL_SECONDS,
    build_llm_kwargs,
    build_redis_url,
    parse_dragonfly_uri,
)

mcp = FastMCP(
    name="dfly-harness-agent",
    instructions=(
        "Consult a running DragonflyDB conversational-agent harness. This is not a "
        "database client: it is the same LangGraph agent a human talks to in the web "
        "UI, with its own semantic cache, long-term memory store, domain knowledge "
        "base, and its own MCP tools onto Dragonfly.\n\n"
        "Use `ask` for anything that needs the agent to reason, answer in prose, or "
        "query the underlying data. Pass tool_mode=True when the question needs the "
        "agent to actually hit Dragonfly (equivalent to the #DFLY-TOOL-ON trigger in "
        "the chat UI) rather than answer from context alone. Reuse one session_id "
        "across related turns so the conversation keeps its history. A session's first "
        "`ask` or `ask_guided` must also pass datasets: a list of names from "
        "`list_datasets`, or \"all\"; the session can query only those from then on.\n\n"
        "Two workflows for data questions, your choice: `ask(tool_mode=True)` alone "
        "lets the agent pick the table and columns itself (it calls Dragonfly's own "
        "introspection tools and may use a cached, previously-confirmed query shape); "
        "fastest, no setup. Or go guided, the same upfront confirm step a human gets "
        "from the web UI's table/column picker: call `list_datasets` to see the "
        "available tables, `describe_table` on the one you want to pin down its "
        "columns, then `ask_guided` with that table and the columns you chose -- the "
        "agent answers using only that table/columns instead of guessing. Reach for "
        "guided when you already know the right table or want the query's shape "
        "pinned down rather than left to the model.\n\n"
        "Use `search_knowledge` to pull curated domain facts directly, without an LLM "
        "round trip, when you only need reference material. Use `list_datasets` to see "
        "which datasets the agent can query before asking about one by name. "
        "`list_decisions` exposes the trusted (tool, shape) ledger and is available "
        "only to a librarian account."
    ),
)

_user_id: str = ""
_role: str = ""
_llm = None
_cache = None
_store = None
_checkpointer = None
_compiled_graphs: dict[str, object] = {}
_compiled_graphs_lock = threading.Lock()
_worker_task = None

MCP_REQUEST_TIMEOUT_S = 600


def _s(v):
    return v.decode() if isinstance(v, bytes) else v


def _log(tool: str, detail: str = "") -> None:
    # stderr, never stdout: stdout carries the JSON-RPC stream and any stray
    # write to it corrupts the session.
    print(f"[inbound-mcp] tool={tool} {detail}".rstrip(), file=sys.stderr, flush=True)


def _get_compiled(session_id: str):
    with _compiled_graphs_lock:
        if session_id not in _compiled_graphs:
            _compiled_graphs[session_id] = build_graph(
                _llm, _cache, _user_id, session_id, _store._redis
            ).compile(checkpointer=_checkpointer, store=_store)
        return _compiled_graphs[session_id]


async def _ask_impl(message: str, session_id: str | None, tool_mode: bool) -> tuple[str, dict]:
    """The reply text and its message's additional_kwargs: the answer path,
    tokens, tool_log_refs and cache status the auditor records."""
    session_id = session_id or f"mcp:{_user_id}"
    compiled = _get_compiled(session_id)
    # Saved by _lock_in_datasets before the turn was dispatched.
    selection = await load_session_datasets(_store, _user_id, session_id) or []
    cfg = {
        "configurable": {
            "thread_id": session_id,
            "tool_mode": tool_mode,
            "compiled_graph": compiled,
            "channel": "inbound_mcp",
            "dataset_names": [ds["name"] for ds in selection if ds.get("name")],
        }
    }
    result = await compiled.ainvoke(
        {"messages": [HumanMessage(content=message)], "memories": [], "knowledge": [], "catchall_scope": None},
        config=cfg,
    )
    last = result["messages"][-1]
    return last.content, getattr(last, "additional_kwargs", {}) or {}


async def handle_mcp_ask(fields: dict) -> None:
    """Run one dequeued request stream entry and publish its answer.

    Mirrors app.py's handle_api_request, except that it calls this process's own
    _ask_impl rather than _handle_chat_turn: what a turn asked here means is
    unchanged -- still no long-term memory extraction, no sql_wizard, no
    scheduler re-arming -- and only how it is dispatched and recorded is new.
    """
    started_at = time.time()
    try:
        reply, meta = await _ask_impl(
            fields["prompt"], fields["session_id"], fields.get("tool_mode") == "1"
        )
    except Exception as e:
        # Answer the waiting caller, then re-raise anyway: the deliberate
        # consequence is that the entry stays unacked in cg_mcp_agent's
        # pending-entries list for later failure analysis, exactly as app.py's
        # handler does it.
        await choreo.publish_response(
            _store._redis, fields, outcome="error", timeout_s=MCP_REQUEST_TIMEOUT_S,
            reply=str(e), error=str(e), started_at=started_at,
        )
        raise
    await choreo.publish_response(
        _store._redis, fields, outcome="ok", timeout_s=MCP_REQUEST_TIMEOUT_S, reply=reply,
        started_at=started_at,
        **{k: meta[k] for k in ("path", "tokens", "tool_log_refs", "cache") if k in meta},
    )


async def _dispatch(message: str, session_id: str | None, tool_mode: bool) -> str:
    """Submit one turn onto this session's request stream and wait for the
    worker main() starts to answer it.

    The session id is resolved here rather than left to _ask_impl's own default:
    submit_request builds the request stream key from the id it is handed and
    wait_for_response builds the reply key from the id it is handed, so a single
    resolved string has to reach both.
    """
    resolved = session_id or f"mcp:{_user_id}"
    request_id = await choreo.submit_request(
        _store._redis, session_id=resolved, channel="inbound_mcp", actor=_user_id,
        prompt=message, tool_mode=tool_mode,
        active_sessions_key=choreo.MCP_ACTIVE_SESSIONS_KEY,
    )
    response = await choreo.wait_for_response(
        _store._redis, resolved, request_id, timeout=MCP_REQUEST_TIMEOUT_S
    )
    if response is None:
        return (
            f"No response within {MCP_REQUEST_TIMEOUT_S}s. The turn may still complete; "
            f"it was submitted as request_id {request_id}."
        )
    if response.get("outcome") == "error":
        return f"The agent could not answer: {response.get('error')}"
    return response.get("reply", "")


async def _dataset_names() -> list[str]:
    """Every queryable dataset (search index) name, minus the harness's own."""
    return sorted(
        name
        for name in (_s(raw) for raw in await _store._redis.execute_command("FT._LIST"))
        if not name.startswith(INDEX_NAMESPACE)
    )


async def _lock_in_datasets(session_id: str | None, datasets: list[str] | str | None) -> tuple[list[str], str | None]:
    """The session's dataset names, saving `datasets` first if the session has
    no selection yet -- same rules as app.py's API route: required on a
    session's first call (a list of names, or "all" for every dataset that
    exists now), fixed after. Returns (names, None), or ([], error message)."""
    session_id = session_id or f"mcp:{_user_id}"
    saved = await load_session_datasets(_store, _user_id, session_id)
    if saved is not None:
        names = sorted(ds["name"] for ds in saved)
        if isinstance(datasets, list) and sorted(set(datasets)) != names:
            return [], f"This session's datasets are already set to {names} and can't change."
        return names, None
    if datasets is None:
        return [], (
            "This session has no dataset selection yet. Pass datasets=[<dataset names>] "
            '(see list_datasets) or datasets="all".'
        )
    available = await _dataset_names()
    if datasets == "all":
        names = available
    elif isinstance(datasets, list) and all(isinstance(n, str) for n in datasets):
        names = sorted(set(datasets) & set(available))
    else:
        return [], 'datasets must be a list of dataset names, or "all".'
    if not names:
        return [], "None of the given datasets exist."
    await save_session_datasets(_store, _user_id, session_id, [{"name": n} for n in names])
    return names, None


@mcp.tool()
async def ask(
    message: str, session_id: str | None = None, tool_mode: bool = False,
    datasets: list[str] | str | None = None,
) -> str:
    """Ask the harness agent a question and get its reply.

    Continuity within a session_id comes from the LangGraph checkpoint alone.
    Unlike the web app, this process does no long-term memory extraction: a turn
    asked here is never mined into the memory store, so the agent will not recall
    it in a later session outside this session_id. Recall of memories written by
    the web app or CLI still works normally.

    session_id defaults to one stable thread per authenticated user. Pass an
    explicit id to keep separate lines of questioning apart. tool_mode=True is
    the #DFLY-TOOL-ON trigger: it lets the agent call its Dragonfly tools -- for
    a data question, the agent picks the table/columns itself. Prefer
    `ask_guided` instead when you want to pin those down yourself first.

    datasets sets which datasets the session may query: a list of names from
    `list_datasets`, or "all" for every dataset that exists now. Required on a
    session's first call, fixed after, so later calls can omit it.
    """
    _log("ask", f"session={session_id or f'mcp:{_user_id}'} tool_mode={tool_mode}")
    _names, error = await _lock_in_datasets(session_id, datasets)
    if error:
        return error
    return await _dispatch(message, session_id, tool_mode)


async def _run_sql_direct(sql: str) -> list[list]:
    """SHOW TABLES / DESCRIBE <table>, straight through sql_query, bypassing the
    LLM entirely -- same direct-call path app.py's Tools Form and its own
    table/column picker wizard use (_call_tool_raw/_sql_wizard_names), just
    reimplemented here so this process stays independent of app.py."""
    tools = filter_tools_for_role(await _get_dfly_tools(False), _role)
    tool = next((t for t in tools if t.name == "sql_query"), None)
    if tool is None:
        raise RuntimeError("sql_query tool is not available for this role")
    raw = await tool.ainvoke({"sql": sql})
    if isinstance(raw, list):
        parts = [block.get("text", "") for block in raw if isinstance(block, dict) and "text" in block]
        result = "\n".join(parts) if parts else json.dumps(raw, default=str)
    elif isinstance(raw, dict):
        result = json.dumps(raw, default=str)
    else:
        result = str(raw)
    return json.loads(result)["rows"]


@mcp.tool()
async def describe_table(table: str) -> list[str]:
    """Column names for one table/index -- the second step of the guided
    workflow, after `list_datasets` names the table. No LLM involved, so the
    result is exactly what's in Dragonfly right now.
    """
    _log("describe_table", f"table={table}")
    await count_op(_store._redis, "direct:inbound_mcp:describe_table")
    rows = await _run_sql_direct(f"DESCRIBE {table}")
    return [row[0] for row in rows]


@mcp.tool()
async def ask_guided(
    message: str, table: str, columns: list[str], session_id: str | None = None,
    datasets: list[str] | str | None = None,
) -> str:
    """Ask a data question with the table and columns already pinned down,
    instead of letting the agent pick them itself -- the same upfront-confirm
    step the web UI's table/column picker gets a human to do before any query
    runs. Call `list_datasets` then `describe_table` first to choose `table`
    and `columns`. Always runs in tool mode; session_id and datasets behave
    like `ask`, and `table` must be one of the session's datasets.
    """
    _log("ask_guided", f"session={session_id or f'mcp:{_user_id}'} table={table} columns={columns}")
    names, error = await _lock_in_datasets(session_id, datasets)
    if error:
        return error
    if table not in names:
        return f"'{table}' isn't one of this session's datasets ({', '.join(names)})."
    constraint = (
        f"(Already confirmed: use only table '{table}' restricted to columns: "
        f"{', '.join(columns)}. Answer using only that table and those columns.)"
    )
    return await _dispatch(f"{message}\n\n{constraint}", session_id, tool_mode=True)


@mcp.tool()
async def search_knowledge(query: str) -> list[dict]:
    """Search the curated domain knowledge base directly, with no LLM round trip.

    Returns the matching facts as {"title", "text", "domain"}. Use this when you
    want reference material rather than an answer.
    """
    _log("search_knowledge", f"query_len={len(query)}")
    await count_op(_store._redis, "direct:inbound_mcp:search_knowledge")
    return await _search_domain_facts(_store, query)


@mcp.tool()
async def list_datasets() -> list[dict]:
    """List the datasets the agent can query, as {"name", "description"}.

    Names come from the live search indexes, so this reflects what is actually
    queryable right now rather than a maintained list.
    """
    _log("list_datasets")
    await count_op(_store._redis, "direct:inbound_mcp:list_datasets")
    names = await _dataset_names()
    descriptions = await get_dataset_descriptions(_store)
    return [{"name": name, "description": descriptions.get(name, "")} for name in names]


@mcp.tool()
async def list_decisions() -> list[dict]:
    """The decision ledger: every (tool, shape) pair the agent has recorded as
    trusted, newest confirmation first. Requires a librarian account.
    """
    _log("list_decisions", f"role={_role}")
    await count_op(_store._redis, "direct:inbound_mcp:list_decisions")
    if _role != "librarian":
        return [{"error": "requires the librarian role"}]
    entries = []
    async for raw_key in _store._redis.scan_iter(match=f"{DECISION_KEY_PREFIX}*", count=200):
        key = _s(raw_key)
        data = {_s(k): _s(v) for k, v in (await _store._redis.hgetall(key)).items()}
        if not data:
            continue
        entries.append({
            "shape_key": key[len(DECISION_KEY_PREFIX):],
            "tool": data.get("tool", ""),
            "shape": data.get("shape", ""),
            "status": data.get("status", ""),
            "confirmations": int(data.get("confirmations") or 0),
            "corrections": int(data.get("corrections") or 0),
            "first_confirmed_at": float(data.get("first_confirmed_at") or 0),
            "last_confirmed_at": float(data.get("last_confirmed_at") or 0),
            "last_corrected_at": float(data.get("last_corrected_at") or 0),
        })
    entries.sort(key=lambda e: e["last_confirmed_at"], reverse=True)
    return entries


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Inbound MCP server onto the harness agent")
    p.add_argument(
        "-U", "--uri", default=build_redis_url(),
        help="DragonflyDB connection URI (default: %(default)s)",
    )
    p.add_argument("--user-id", default=None, help="Account ID; DFLY_USER_ID wins if set")
    p.add_argument("--api-key", default=None, help="Account API key; DFLY_API_KEY wins if set")
    p.add_argument("--ttl", type=int, default=SESSION_TTL_SECONDS, help="Session TTL in seconds")
    return p.parse_args()


async def main() -> None:
    global _user_id, _role, _llm, _cache, _store, _checkpointer, _worker_task

    args = parse_args()
    # Env beats the flags: an API key passed as an argv flag is readable in a
    # process listing, and MCP clients set per-server env anyway. The flags are
    # a manual-testing fallback.
    user_id = os.getenv("DFLY_USER_ID") or args.user_id
    api_key = os.getenv("DFLY_API_KEY") or args.api_key
    if not user_id or not api_key:
        print(
            "Both an account ID and an API key are required. Set DFLY_USER_ID and "
            "DFLY_API_KEY, or pass --user-id and --api-key.",
            file=sys.stderr,
        )
        sys.exit(2)

    redis_url = args.uri
    host, port, username, password, use_tls = parse_dragonfly_uri(redis_url)
    _configure_dfly_mcp(host, port, username, password, use_tls)
    # Open the outbound dfly-mcp session now, in this startup task, rather than
    # lazily on whichever tool call reaches it first: a bare tool handler
    # (describe_table) calling _get_dfly_tools as its first action reliably
    # deadlocked here (the dfly-mcp child came up but the handshake never
    # completed), while ask() -- which only reaches _get_dfly_tools indirectly,
    # via the graph's own tool loop -- did not. Root cause not fully pinned
    # down; eager warmup here sidesteps it for every caller.
    await _get_dfly_tools(False)

    # Authenticate before the vectorizer, not after: loading sentence-transformers
    # takes tens of seconds, and a bad key has to be rejected in well under a
    # second. This needs its own short-lived client because the store that would
    # otherwise supply one is not open yet.
    auth_client = aioredis.from_url(redis_url, decode_responses=True, **RESILIENT_CONNECTION_ARGS)
    try:
        role = await verify_api_key(auth_client, user_id, api_key)
    finally:
        await auth_client.aclose()
    if role is None:
        print(f"Authentication failed for user {user_id!r}.", file=sys.stderr)
        sys.exit(3)

    _user_id = user_id
    _role = role

    vectorizer = HFTextVectorizer(model=EMBEDDING_MODEL)
    # Not overwrite=True like agent.py and app.py: that drops and recreates the
    # shared cache index, and this process is a guest on an instance the web app
    # is serving from.
    _cache = build_semantic_cache(vectorizer, redis_url, CACHE_DISTANCE_THRESHOLD, overwrite=False)
    _llm = ChatOpenAI(temperature=LLM_TEMPERATURE_CHAT, **build_llm_kwargs())

    async with open_memory(redis_url, args.ttl, vectorizer) as (checkpointer, store):
        _checkpointer = checkpointer
        _store = store
        # create_task, not run_coroutine_threadsafe: unlike app.py this
        # process has exactly one event loop. One worker, because it serves
        # exactly one stdio caller. Its own registry and group are what keep
        # app.py's cg_agent workers from ever discovering these sessions and
        # running the API door's handler against them.
        #
        # The module-level reference is not decoration: the loop holds only a
        # weak one, so a collected task would leave every `ask` to block for
        # MCP_REQUEST_TIMEOUT_S and then report a timeout, with nothing
        # anywhere saying the worker had gone.
        _worker_task = asyncio.create_task(choreo.run_agent_worker(
            store._redis, handle_mcp_ask,
            active_sessions_key=choreo.MCP_ACTIVE_SESSIONS_KEY, group=choreo.CG_MCP_AGENT,
        ))
        print(
            f"[inbound-mcp] serving user={_user_id} role={_role} "
            f"dragonfly={host}:{port} {'TLS' if use_tls else 'plaintext'}",
            file=sys.stderr,
            flush=True,
        )
        await mcp.run_stdio_async(show_banner=False)


if __name__ == "__main__":
    asyncio.run(main())
