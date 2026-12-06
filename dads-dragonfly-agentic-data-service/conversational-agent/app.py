# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""
  case
Bottle web UI for the DragonflyDB conversational agent — multi-user, per-user memory isolation.

Memory is namespaced per user: ("user", <user_id>, "long_term").
Multiple browser tabs can run concurrently, each with a different user+session context.
Identity is carried in the URL — no cookies required.

Routes:
  GET  /                                       user picker
  POST /user/new                               validate user_id → /u/<user_id>/
  GET  /u/<user_id>/                           session picker for this user
  POST /u/<user_id>/session/new                new session → chat
  POST /u/<user_id>/session/select             resume session → chat
  POST /u/<user_id>/session/delete             delete session and its memories
  GET  /u/<user_id>/chat/<session_id>          chat page
  POST /u/<user_id>/chat/<session_id>/message  JSON: send message
  GET  /u/<user_id>/chat/<session_id>/sql_wizard/columns  ?table=X → column names, for the table/column picker modal
  POST /u/<user_id>/chat/<session_id>/mcp_rebuild JSON: rebuild+restart dfly-mcp
  POST /u/<user_id>/chat/<session_id>/summarize JSON: summarize memories
  POST /u/<user_id>/chat/<session_id>/end      JSON: end session
  GET  /u/<user_id>/facts                      review/edit facts & preferences
  POST /u/<user_id>/facts/update               JSON: {key, text} → update entry
  POST /u/<user_id>/facts/delete               JSON: {key} → delete entry
  POST /u/<user_id>/facts/add                  JSON: {type, text} → add entry

Usage:
    python app.py [-U uri] [--threshold float] [--ttl int] [--web-port int]

    -U/--uri takes a single DragonflyDB connection URI, e.g.
    redis://host:6379 or rediss://user:pass@host:6385 (rediss:// enables TLS).
"""

import asyncio
import concurrent.futures
import json
import os
os.environ.setdefault("HF_HUB_OFFLINE", "1")
import re
import socket
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import Optional
from wsgiref.simple_server import WSGIServer, WSGIRequestHandler, make_server
import socketserver

import bottle
from bottle import request, response, redirect
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph
from langgraph.store.base import BaseStore
from redisvl.utils.vectorize import HFTextVectorizer

from agent import (
    AgentState,
    BASE_SYSTEM_PROMPT,
    BROWSER_TOOLS_FORM_HINT,
    _CATCHALL_PATTERNS,
    _ainvoke_with_retry,
    _compress_prompt_messages,
    _ground_user_turn,
    _reset_via_graph_control,
    _fetch_memories,
    _is_catchall,
    _search_domain_facts,
    _system_knowledge_ns,
    _user_ns,
    _user_session_ns,
    _user_sessions_index_ns,
    get_static_knowledge_block,
    invalidate_static_knowledge_block,
    _estimate_tokens,
    _record_tokens,
    extract_and_store,
    EMPTY_RESPONSE_PLACEHOLDER,
    _DFLY_TOOL_TRIGGER_RE,
    _DFLY_ASSISTED_TRIGGER_RE,
    _DFLY_LOOKUP_TRIGGER_RE,
    DFLY_ASSISTED_TRIGGER,
    rewrite_as_standalone_question,
    asks_the_user,
    uses_memories,
    is_tool_mode_nudge,
    is_tool_mode_nudge_semantic,
    is_system_capability_question,
    system_capability_explanation,
    dataset_unavailable_message,
    check_dataset_scope,
    DFLY_TOOL_SYSTEM_NOTE,
    _configure_dfly_mcp,
    rebuild_dfly_mcp,
    _run_tool_chat,
    load_session_datasets,
    save_session_datasets,
    run_approved_cardinality_override,
    _truncate_at_special_token,
    _split_think_block,
    _delete_tool_log_for_session,
    _get_dfly_tools,
    _log_tool_use,
    _HELP_RE,
    parse_verbatim_tool_call,
    count_op,
    _correlated_sql_hints,
    is_message_on_topic,
    get_dataset_descriptions,
    get_dataset_tag_keywords,
    set_dataset_description,
    log_librarian_sample,
    create_account_if_missing,
    filter_tools_for_role,
    redis_command_confirmation_message,
    generate_api_key,
    get_user_role,
    revoke_api_key,
    set_password,
    verify_api_key,
    verify_login,
    build_semantic_cache,
    open_memory,
)
import auditor
import choreo
import report
import scheduler
from semanticcache import DragonflySemanticCache
from settings import (
    ASSISTED_HISTORY_MESSAGES,
    CACHE_DISTANCE_THRESHOLD,
    DATA_LIBRARIAN_PASSWORD,
    DATA_LIBRARIAN_USERNAME,
    build_llm_kwargs,
    DECISION_KEY_PREFIX,
    EMBEDDING_MODEL,
    EXEMPLAR_KEY_PREFIX,
    EXTRACTION_EVERY_N,
    LLM_MODEL,
    LLM_TEMPERATURE_CHAT,
    LLM_TEMPERATURE_EXTRACTION,
    SCHEDULER_JOB_KEY_PREFIX,
    SCHEDULER_POLL_INTERVAL_SECONDS,
    SESSION_IDLE_CONSOLIDATE_SECONDS,
    SESSION_TTL_SECONDS,
    TOOL_CALL_STDOUT_LOG,
    TOOL_JSON_NUDGE_ENABLED,
    TOOL_JSON_NUDGE_TEXT,
    TOOL_LOG_CONFIDENT_COUNT,
    TOOL_LOG_INDEX_NAME,
    TOOL_LOG_KEY_PREFIX,
    TOOL_LOG_TTL_SECONDS,
    TOOL_MODE_HISTORY_MESSAGES,
    TOPK_SESSION_KEY,
    TOPK_USER_KEY,
    WEB_PORT,
    build_redis_url,
    parse_dragonfly_uri,
)

_USER_ID_RE = re.compile(r'^[\w\-]{1,64}$')

# ── activity log ContextVar ───────────────────────────────────────────────────
_activity_log: ContextVar[list] = ContextVar("activity_log", default=[])


def _log(type_: str, msg: str, detail: str = "") -> dict:
    return {"type": type_, "msg": msg, "detail": detail}


# ── background asyncio event loop ─────────────────────────────────────────────
_loop = asyncio.new_event_loop()
threading.Thread(target=_loop.run_forever, daemon=True, name="aio-worker").start()


def run_async(coro):
    return asyncio.run_coroutine_threadsafe(coro, _loop).result(timeout=600)


# The same 600 run_async's own .result(timeout=600) uses, so a caller that
# submits through choreo and then waits is held to one number rather than two.
# They are not quite interchangeable: run_async's clock starts first, so
# wait_for_response gives up its last second to make sure it is the one that
# returns and the route can answer 504 instead of dying on the future.
REQUEST_TIMEOUT_S = 600

# How many cg_agent consumers run in this one process. Each is a separate
# asyncio task awaiting its own handler calls inline, so this number -- not
# anything inside choreo.py -- is what lets concurrent API callers' turns
# overlap on _loop instead of queuing behind one another. A tunable, not a
# tuned value: picked to restore the concurrency the direct-call path already
# had, not to size this for real load.
API_WORKER_COUNT = 4


# ── global shared state ───────────────────────────────────────────────────────
_vectorizer: Optional[HFTextVectorizer] = None
_cache: Optional[DragonflySemanticCache] = None
_llm: Optional[ChatOpenAI] = None
_extraction_llm: Optional[ChatOpenAI] = None
_checkpointer = None
_store = None
_memory = None

_session_ttl_minutes: int = 1440  # derived from --ttl at startup
_tool_json_nudge_enabled: bool = TOOL_JSON_NUDGE_ENABLED  # set from --tool-json-nudge at startup

# Per-user compiled LangGraph instances; built lazily on first use per user_id.
_compiled_graphs: dict[str, object] = {}
_compiled_graphs_lock = threading.Lock()

_SESSION_SHARED_MEMORY_KEY = "_shared_memory_opt_in"


@dataclass
class _SessionState:
    """What this process holds for one session_id. An absent entry in _sessions,
    or a None field, means nothing is cached here yet (e.g. after a restart)."""

    # Conversation history; None until loaded from the checkpoint or the first turn.
    messages: Optional[list[BaseMessage]] = None
    turns: int = 0
    # Selected datasets for semantic routing -- a snapshot of
    # list_search_indexes' entries (name/key_type/fields) taken at selection
    # time, so scoring a message doesn't need a fresh MCP round-trip. Locked
    # once set; None means "not chosen yet", which is treated as unrestricted
    # rather than blocking everything -- see is_message_on_topic.
    datasets: Optional[list[dict]] = None
    # Whether this session's semantic-cache entries join the shared memory
    # pool, locked in alongside the datasets (see chat_select_datasets). Opting
    # in only makes individual responses shareable (via chat_share_entry) and
    # lets this session's cache lookups search other sessions' shared entries.
    shared_memory: Optional[bool] = None
    # The exact prompt that was just nudged toward Tool Mode. Re-sending it
    # unchanged answers it directly once; any other message clears it.
    nudge_bypass: Optional[str] = None
    # "pending" while a background extraction runs, "complete" once done.
    extraction_status: Optional[str] = None
    # The in-flight extraction future, so /end waits for it instead of racing a
    # second extract_and_store over the same messages.
    pending_extraction: Optional[concurrent.futures.Future] = None
    # How many of `messages` have been handed to extraction. Advanced at
    # schedule time, not on completion, so a second run scheduled before the
    # first finishes can't reprocess the same messages.
    extracted_upto: int = 0


_sessions: dict[str, _SessionState] = {}


def _session(session_id: str) -> _SessionState:
    return _sessions.setdefault(session_id, _SessionState())


# Guards the read-slice-advance of _SessionState.extracted_upto against a claim
# arriving from any thread other than _loop's: today both claimants (the
# periodic one in _handle_chat_turn and _extract_session_tail, reached from the
# scheduler's idle_consolidate job and, via run_async, from
# _end_session_cleanup) run as coroutines on _loop, but a claim from a WSGI
# request thread would otherwise be preemptible by the GIL between its read and
# its write, letting both sides hand the identical slice to extract_and_store
# and double-store those facts. Held only across dict/slice work, never across
# an await or any I/O.
_extracted_upto_lock = threading.Lock()


def _claim_session_tail(session_id: str) -> list[BaseMessage]:
    """Take the messages not yet handed to extraction and advance the watermark
    past them in one atomic step, so no concurrent caller can claim the same
    range. Returns [] when there is nothing new, which every caller treats as
    "someone else already did this work"."""
    with _extracted_upto_lock:
        state = _session(session_id)
        messages = list((state.messages or [])[state.extracted_upto:])
        state.extracted_upto += len(messages)
        return messages


# ── graph factory ─────────────────────────────────────────────────────────────

# The answer path for every return that stops at a table/column picker problem
# rather than at the picker itself.
_PICKER_ERROR = {"path": "picker_error"}


def build_web_graph(llm: ChatOpenAI, cache: DragonflySemanticCache, user_id: str) -> StateGraph:
    ns = _user_ns(user_id)

    async def retrieve_memories(state: AgentState, config: RunnableConfig, *, store: BaseStore) -> dict:
        log = _activity_log.get()
        if not state["messages"]:
            return {"memories": [], "knowledge": []}
        query = state["messages"][-1].content
        session_id = config["configurable"]["thread_id"]
        session_ns = _user_session_ns(user_id, session_id)

        catchall = _is_catchall(query)
        log.append(_log("MEMORY_SEARCH", f'Querying long-term store: "{query[:70]}"'))
        items, lt_count, sess_count = await _fetch_memories(store, ns, session_ns, query, catchall=catchall)
        if catchall:
            log.append(_log("MEMORY_FOUND",
                f"Catch-all recall: {lt_count} user-scoped + {sess_count} session-scoped"))
        else:
            log.append(_log("MEMORY_FOUND",
                f"{lt_count} user-scoped + {sess_count} session-scoped retrieved"))
        memories = []
        for txt, key in items:
            memories.append(txt)
            log.append(_log("MEMORY_ITEM", txt[:120], f"key: {key}"))

        selected = await _get_session_datasets(user_id, session_id) or []
        knowledge = await _search_domain_facts(
            store, query, dataset_names=[ds.get("name") for ds in selected if ds.get("name")],
        )
        log.append(_log("KNOWLEDGE_SEARCH", f"{len(knowledge)} domain fact(s) matched"))
        for fact in knowledge:
            log.append(_log("KNOWLEDGE_ITEM", fact["title"][:120], f"domain: {fact['domain']}"))
        return {"memories": memories, "knowledge": knowledge}

    async def needs_lookup(text: str, selected_datasets: Optional[list[dict]]) -> bool:
        """Assisted mode's routing test, the same one that decides the Tool
        Mode nudge below: with datasets selected, the question must be on
        topic for them; with none, data-ish phrasing is enough."""
        if not selected_datasets:
            return is_tool_mode_nudge(text) or await is_tool_mode_nudge_semantic(cache._vectorizer, text)
        descriptions = await get_dataset_descriptions(_store)
        tag_keywords = await get_dataset_tag_keywords(_store, selected_datasets)
        on_topic, _ = await is_message_on_topic(
            cache._vectorizer, text, selected_datasets, descriptions, tag_keywords
        )
        return on_topic

    async def chat(state: AgentState, config: RunnableConfig, *, store: BaseStore) -> dict:
        log = _activity_log.get()
        user_msg = state["messages"][-1].content
        tool_mode = bool(config["configurable"].get("tool_mode"))
        # Default is deliberately not "browser": a call that forgot to set this
        # (a bug, not a real channel) should silently lose a UI convenience
        # hint, never gain a wrong instruction to click a button that isn't there.
        channel = config["configurable"].get("channel", "unknown")

        # Looked up here (rather than down with the dataset-routing check
        # below) so the capability answer can name this session's selected
        # dataset(s) -- otherwise "what can you do?" only ever mentioned
        # "Tool On" and never told the user what data Tool On actually reaches.
        routing_session_id = config["configurable"]["thread_id"]
        # Not _session(...).datasets: that cache is empty after a restart,
        # which left the table picker offering every table on the server.
        selected_datasets = await _get_session_datasets(user_id, routing_session_id)
        dataset_names = [ds.get("name") for ds in (selected_datasets or []) if ds.get("name")]

        # sql_query's GROUP BY cardinality guard stopped the last turn and asked
        # the user to approve; an approval reruns that question with the guard
        # off for this one turn.
        override = await run_approved_cardinality_override(
            llm, _store._redis, cache._vectorizer, user_id, routing_session_id, user_msg,
            compiled_graph=config["configurable"].get("compiled_graph"), config=config,
            dataset_names=dataset_names,
        )
        if override:
            content, tokens, tool_log_refs, _path = override
            log.append(_log("CARDINALITY_OVERRIDE", "User approved a high-cardinality GROUP BY — reran the question"))
            await _record_tokens(_store._redis, user_id, routing_session_id, tokens)
            override_kwargs = {"path": "cardinality_rerun", "tokens": tokens}
            if tool_log_refs:
                override_kwargs["tool_log_refs"] = tool_log_refs
            return {"messages": [AIMessage(content=content, additional_kwargs=override_kwargs)]}

        if is_system_capability_question(user_msg):
            log.append(_log("SYSTEM_INFO", "System/capability question — answering directly, no LLM call"))
            return {"messages": [AIMessage(content=system_capability_explanation(
                dataset_names, how_to_enable='select "Manual-Query-Mode" or "Assisted-Query-Mode" beside the message box',
            ), additional_kwargs={"path": "capability"})]}

        # Checked before the tool_mode branch (like the capability check above)
        # so it short-circuits regardless of Tool Mode state -- this exact
        # question ("what do you know about me?") was observed causing two
        # separate failures otherwise: in tool mode, only the latest message is
        # ever kept as context (see TOOL_MODE_HISTORY_MESSAGES), so the model
        # would never see the earlier turns this question is actually asking
        # about; in plain chat, the model ignored real memories already
        # injected into its system prompt and answered with a canned "I don't
        # have access..." refusal instead. Answering straight from the store
        # sidesteps both.
        if _is_catchall(user_msg):
            session_id = config["configurable"]["thread_id"]
            # The store only holds what extraction has already run on, which by
            # default is every EXTRACTION_EVERY_N turns -- so "what do you know
            # about me?" on turn 2 answered "nothing" right after the user
            # introduced themselves. Finish any in-flight periodic run, then
            # extract the unclaimed tail, before reading the store.
            pending = _session(session_id).pending_extraction
            if pending is not None and not pending.done():
                await asyncio.wrap_future(pending)
            log.append(_log("MEMORY_RECALL", "Memory-recall question — extracting this session's unsaved turns, then answering from the store"))
            await _extract_session_tail(user_id, session_id)
            answer = await _answer_memory_recall(user_id, session_id)
            return {"messages": [AIMessage(content=answer, additional_kwargs={"path": "memory_recall"})]}

        # Assisted mode: the caller never turns Tool Mode on. Each turn is
        # rewritten into a standalone question and, if that question is about
        # the selected data, answered by the tool loop on that question alone,
        # without the thread reset Tool Mode does, so the conversation survives.
        assisted = bool(config["configurable"].get("assisted"))
        lookup_question: Optional[str] = None
        if assisted and not _HELP_RE.search(user_msg):
            question = await rewrite_as_standalone_question(llm, state["messages"], ASSISTED_HISTORY_MESSAGES)
            if config["configurable"].get("force_lookup"):
                lookup_question = question
                tool_mode = True
                log.append(_log("ASSISTED_LOOKUP", "Look it up requested — looking it up", question))
            elif await needs_lookup(question, selected_datasets):
                lookup_question = question
                tool_mode = True
                log.append(_log("ASSISTED_LOOKUP", "Data question — looking it up", question))
            else:
                log.append(_log("ASSISTED_CHAT", "Not a data question — answering conversationally", question))

        # owen adding help response:
        is_help_trigger = not assisted and is_tool_mode_nudge(user_msg)
        if not assisted and not is_help_trigger:
            is_help_trigger = await is_tool_mode_nudge_semantic(cache._vectorizer, user_msg)
            if is_help_trigger:
                log.append(_log("TOOL_MODE_NUDGE", "Regex missed but semantic fallback matched — nudging toward Tool Mode"))

        # This session's shared-memory opt-in (see chat_select_datasets) --
        # used below to scope the semantic-cache check/store calls, not just
        # dataset-routing. selected_datasets/dataset_names were already
        # resolved above, ahead of the capability-question check.
        shared_memory_enabled = await _get_session_shared_memory(user_id, routing_session_id) or False

        # Only nudge toward Tool Mode when the message is actually relevant to
        # this session's selected dataset(s) -- turning Tool Mode on can't
        # help answer a question about something outside the bound data (e.g.
        # "how many species of birds..." when the session's dataset is music
        # reviews), so nudging there is just noise. No selection yet is
        # treated as unrestricted, same convention as the dataset-routing
        # check below.
        #
        # Two ways this fires: (a) is_help_trigger already caught data-ish
        # *phrasing* above (regex/exemplar match on how the ask is worded) --
        # checked here for topic relevance and suppressed if off-topic; (b) the
        # phrasing looked like ordinary conversation but the *content* matches
        # the selected dataset regardless -- e.g. "has anyone reviewed a
        # Yamaha FG10?" against a reviews dataset -- which the phrasing checks
        # can't catch since they key on wording, not topic. Only originates a
        # nudge (b) when Tool Mode is off; no point nudging to turn on
        # something already on.
        if selected_datasets and not assisted and (is_help_trigger or not tool_mode):
            descriptions = await get_dataset_descriptions(_store)
            tag_keywords = await get_dataset_tag_keywords(_store, selected_datasets)
            on_topic, score = await is_message_on_topic(
                cache._vectorizer, user_msg, selected_datasets, descriptions, tag_keywords
            )
            if is_help_trigger and not on_topic:
                log.append(_log(
                    "TOOL_MODE_NUDGE_SUPPRESSED",
                    f"Data-ish phrasing but off-topic for selected dataset(s) (similarity {score:.2f}) — not nudging",
                ))
                is_help_trigger = False
            elif not is_help_trigger and not tool_mode and on_topic:
                log.append(_log(
                    "TOOL_MODE_NUDGE_TOPIC_MATCH",
                    f"On-topic for selected dataset(s) (similarity {score:.2f}) but Tool Mode is off — nudging",
                ))
                is_help_trigger = True

        # Let a rejected nudge be overridden by simply re-sending the same
        # message: if this exact text was nudged last turn in this session,
        # answer it directly this time instead of nudging again, then clear
        # the entry -- a third identical ask is nudged like normal. Any other
        # message updates/clears the pending text below instead of matching.
        routing_state = _session(routing_session_id)
        if is_help_trigger and routing_state.nudge_bypass == user_msg:
            log.append(_log(
                "TOOL_MODE_NUDGE_BYPASSED",
                "Same prompt repeated right after a nudge — answering directly this time",
            ))
            is_help_trigger = False
            routing_state.nudge_bypass = None
        elif is_help_trigger:
            routing_state.nudge_bypass = user_msg
        else:
            routing_state.nudge_bypass = None

        # Upfront SQL table/column picker wizard: rather than let the model
        # guess a table/columns and correct itself after the fact, ask the
        # user which table and which columns to use *before* any query runs
        # at all. Resolved via a popup in the frontend,
        # not chat turns: this node either (a) returns a "wizard" payload
        # naming the available tables, which the frontend shows as a modal
        # instead of a chat bubble and never records as a real turn (see
        # chat_message's handling of resp_payload["wizard"]), or (b) receives
        # the modal's answer back as sql_wizard_override (table + columns,
        # threaded through _invoke's config) and resolves immediately in the
        # same turn as the original question -- no per-session state needed.
        sql_wizard_constraint: Optional[str] = None
        role: Optional[str] = None
        sql_wizard_override = config["configurable"].get("sql_wizard_override")
        if TOOL_CALL_STDOUT_LOG:
            # Diagnostic for a real, as-yet-unexplained report: a client-supplied
            # sql_wizard (confirmed sent, confirmed correctly threaded through
            # choreo's request stream and _invoke's own cfg construction by
            # direct code reading) was not honored -- the turn took the
            # confident-shape-bypass branch below instead of the override
            # branch, which only happens when sql_wizard_override is falsy here.
            # This print settles, with certainty, whether the value actually
            # reaches this point, rather than inferring it from the tool-call
            # trace alone.
            print(f"\n\n[chat] sql_wizard_override received: {sql_wizard_override!r} "
                  f"(config keys: {sorted(config['configurable'].keys())})\n", flush=True)
        # Not in assisted mode: there's no popup to answer, and the tool loop
        # is already held to the session's selected datasets.
        if tool_mode and not lookup_question and not (_HELP_RE.search(user_msg) or is_help_trigger):
            role = await get_user_role(_store._redis, user_id)
            tools = filter_tools_for_role(await _get_dfly_tools(False), role)
            tool_map = {t.name: t for t in tools}
            if parse_verbatim_tool_call(user_msg, tool_map) is None:
                if sql_wizard_override:
                    table = sql_wizard_override.get("table")
                    requested = sql_wizard_override.get("columns") or []
                    if dataset_names and table not in dataset_names:
                        log.append(_log("SQL_WIZARD_ERROR", f"'{table}' not in this session's selected datasets"))
                        return {"messages": [AIMessage(content=dataset_unavailable_message(table, dataset_names), additional_kwargs=_PICKER_ERROR)]}
                    names, error = await _sql_wizard_names(f"DESCRIBE {table}", role)
                    if error:
                        log.append(_log("SQL_WIZARD_ERROR", f"Couldn't describe '{table}'", error))
                        return {"messages": [AIMessage(content=f"Couldn't describe '{table}': {error}", additional_kwargs=_PICKER_ERROR)]}
                    valid = [c for c in names if c in requested]
                    if not valid:
                        log.append(_log("SQL_WIZARD_ERROR", f"None of the picked columns belong to '{table}'"))
                        return {"messages": [AIMessage(content=f"None of the selected columns belong to '{table}'.", additional_kwargs=_PICKER_ERROR)]}
                    sql_wizard_constraint = (
                        f"The user already confirmed table '{table}' restricted to columns: "
                        f"{', '.join(valid)}. Answer using only that table and those columns."
                    )
                    log.append(_log(
                        "SQL_WIZARD_RESOLVED",
                        f"Columns confirmed for '{table}' via picker — answering the original question now",
                        ", ".join(valid),
                    ))
                else:
                    # Confident-shape bypass: a query template that's already
                    # succeeded TOOL_LOG_CONFIDENT_COUNT+ times for similar-
                    # enough prompts (same "strongly prefer" bar _run_tool_chat's
                    # own hint wording uses) skips the wizard entirely -- the
                    # normal tool loop below re-derives and injects this same
                    # hint on its own.
                    hints = await _correlated_sql_hints(_store._redis, cache._vectorizer, user_msg, user_id)
                    if hints and hints[0]["count"] >= TOOL_LOG_CONFIDENT_COUNT:
                        log.append(_log(
                            "SQL_WIZARD_BYPASS",
                            f"Confident cached query shape (used {hints[0]['count']}x) — skipping table/column picker",
                            hints[0]["shape"],
                        ))
                    else:
                        names, error = await _sql_wizard_names("SHOW TABLES", role)
                        if error:
                            log.append(_log("SQL_WIZARD_ERROR", "Couldn't list tables", error))
                            return {"messages": [AIMessage(content=f"Couldn't list tables: {error}", additional_kwargs=_PICKER_ERROR)]}
                        # Restrict to this session's selected dataset(s) -- SHOW TABLES
                        # lists every table on the server, but the picker must only ever
                        # offer what was chosen for this session (same convention as the
                        # sql_wizard_override validation above and chat_sql_wizard_columns).
                        if dataset_names:
                            names = [n for n in names if n in dataset_names]
                        if not names:
                            log.append(_log("SQL_WIZARD_ERROR", "No tables/indexes available yet"))
                            return {"messages": [AIMessage(content="No data tables are available yet.", additional_kwargs=_PICKER_ERROR)]}
                        log.append(_log("SQL_WIZARD_ASK_TABLE", "New data question — opening table/column picker"))
                        return {"messages": [AIMessage(
                            content="Pick a table and columns to continue.",
                            additional_kwargs={"path": "picker", "wizard": {"tables": names}},
                        )]}

        print(f"USER_MESSAGE: {user_msg}")
        # Grab the compiled graph instance stored in config jul 27
        compiled_graph = config.get("configurable", {}).get("compiled_graph")

        session_id = config["configurable"]["thread_id"]
        _loop = asyncio.get_running_loop()
        hits = None
        if tool_mode:
            log.append(_log("TOOL_MODE", "DragonflyDB tool use enabled for this message — skipping semantic cache"))
        else:
            if not is_help_trigger:
              log.append(_log("CACHE_CHECK", f'Checking semantic cache: "{user_msg[:70]}"'))
              hits = await _loop.run_in_executor(None, lambda: cache.check(
                  prompt=user_msg, user_id=user_id, session_id=session_id, include_shared=shared_memory_enabled))
        if hits:
            dist = hits[0].get("vector_distance", "?")
            dist_str = f"{float(dist):.4f}" if dist != "?" else "?"
            log.append(_log("CACHE_HIT", f"Cache hit — cosine distance: {dist_str}", hits[0]["response"][:120]))
            # "cache" drives the brain icon under the reply; only the entry's
            # owner gets a Forget button (see DragonflySemanticCache.forget).
            # No "add to shared memory" checkbox on a hit: the entry is already
            # cached, and the reply that first stored it carried the checkbox.
            hit_kwargs = {"path": "cache_hit", "cache": {"entry_id": hits[0].get("entry_id"), "status": "hit",
                                    "forgettable": hits[0].get("user_id") == user_id}}
            if dist != "?":
                hit_kwargs["cache"]["distance"] = float(dist)
            return {"messages": [AIMessage(content=hits[0]["response"], additional_kwargs=hit_kwargs)]}

        if not tool_mode:
            log.append(_log("CACHE_MISS", "No cache hit — invoking LLM"))

        n_mem = len(state.get("memories", []))
        n_msg = len(state["messages"])
        system_parts = ["No Apologies. " + BASE_SYSTEM_PROMPT + " Put honesty above all else."]
        static_knowledge = await get_static_knowledge_block(store, dataset_names)
        if static_knowledge:
            system_parts.append("\n" + static_knowledge)
        if tool_mode:
            system_parts.append(DFLY_TOOL_SYSTEM_NOTE)
            if channel == "browser":
                system_parts.append(BROWSER_TOOLS_FORM_HINT)
        if sql_wizard_constraint:
            system_parts.append(sql_wizard_constraint)
        if lookup_question:
            system_parts.append("Answer in plain language as part of the conversation. "
                                "Don't name the tools or queries you used.")

        original_messages = list(state["messages"])
        if lookup_question:
            history = [HumanMessage(content=lookup_question)]
        elif tool_mode:
            history = original_messages[-TOOL_MODE_HISTORY_MESSAGES:] if TOOL_MODE_HISTORY_MESSAGES > 0 else []
            log.append(_log("TOOL_MODE_CONTEXT",
                f"Tool mode: using last {TOOL_MODE_HISTORY_MESSAGES} message(s) as context",
                "resetting stored thread state so no stale data carries over"))
            await _reset_via_graph_control(compiled_graph, config)
        else:
            history = _compress_prompt_messages(original_messages)
        history = _ground_user_turn(history, state.get("memories", []), state.get("knowledge", []))

        n_know = len(state.get("knowledge", []))
        log.append(_log("LLM_CALL", f"Invoking {LLM_MODEL}",
                        f"{n_msg} messages in thread · {n_mem} memories + {n_know} knowledge fact(s) in user turn"
                        + (" · tool use enabled" if tool_mode else "")))
        tool_log_refs: list[dict] = []
        reasoning = None
        path = "chat_llm"
        if tool_mode:
            if role is None:
                role = await get_user_role(_store._redis, user_id)
            content, tokens, tool_log_refs, path = await _run_tool_chat(
                llm, "\n".join(system_parts),
                history,
                _store._redis,
                cache._vectorizer,
                user_id,
                session_id,
                lookup_question or user_msg,
                compiled_graph=compiled_graph,  # <-- Pass as kwarg
                config=config,                 # <-- Pass as kwarg
                role=role,
                dataset_names=dataset_names,
            )
            if isinstance(content, str):
                _, content = _split_think_block(content)
            if tool_log_refs:
                log.append(_log("TOOL_RAW_RESULT",
                    f"{len(tool_log_refs)} tool call(s) logged — raw response(s) available via 'view raw'",
                    ", ".join(r["tool"] for r in tool_log_refs)))
        else:
            resp = await _ainvoke_with_retry(llm, [SystemMessage(content="\n".join(system_parts))] + history)
            content = _truncate_at_special_token(resp.content) if isinstance(resp.content, str) else resp.content
            if isinstance(content, str):
                reasoning, content = _split_think_block(content)
            content = content or EMPTY_RESPONSE_PLACEHOLDER
            if is_help_trigger:
                path = "nudge"
                content = "click the 'Assisted-Query-Mode' radio button to enable data access."
            tokens = (resp.usage_metadata or {}).get("total_tokens", 0)
            if not tokens:
                tokens = _estimate_tokens(user_msg) + _estimate_tokens(content)
        log.append(_log("LLM_RESPONSE", f"Response received ({len(content)} chars)"))
        await _record_tokens(_store._redis, user_id, session_id, tokens)
        if path == "chat_llm" and uses_memories(content, user_msg, state.get("memories", [])):
            path = "chat_memory"
        store_kwargs = {"path": path, "tokens": tokens}
        if not tool_mode and content and asks_the_user(content):
            log.append(_log("CACHE_SKIP", "Reply asks the user a question — not caching it"))
        elif path == "chat_memory":
            log.append(_log("CACHE_SKIP", "Reply draws on this user's saved facts or preferences — not caching it"))
        elif not tool_mode and content:
            cache_metadata = {"reasoning": reasoning} if reasoning else None
            stored_key = await _loop.run_in_executor(None, lambda: cache.store(
                prompt=user_msg, response=content, user_id=user_id, session_id=session_id,
                datasets=dataset_names, metadata=cache_metadata))
            log.append(_log("CACHE_STORE", "Response stored in semantic cache"))
            if stored_key:
                entry_id = stored_key.split(":")[-1]
                store_kwargs["cache"] = {"entry_id": entry_id, "status": "stored", "forgettable": True}
                if shared_memory_enabled:
                    store_kwargs.update(cache_entry_id=entry_id, shareable=True)
        if tool_log_refs:
            store_kwargs["tool_log_refs"] = tool_log_refs
        if lookup_question:
            store_kwargs["lookup_question"] = lookup_question
        return {"messages": [AIMessage(content=content, additional_kwargs=store_kwargs)]}

    g = StateGraph(AgentState)
    g.add_node("retrieve_memories", retrieve_memories)
    g.add_node("chat", chat)
    g.add_edge(START, "retrieve_memories")
    g.add_edge("retrieve_memories", "chat")
    g.add_edge("chat", END)
    return g

# individuals (user_id) each get their own graph:
def _get_compiled(user_id: str):
    with _compiled_graphs_lock:
        if user_id not in _compiled_graphs:
            _compiled_graphs[user_id] = build_web_graph(_llm, _cache, user_id).compile(
                checkpointer=_checkpointer, store=_store
            )
        return _compiled_graphs[user_id]


# ── startup ───────────────────────────────────────────────────────────────────

async def _startup(redis_url: str, ttl: int) -> None:
    global _checkpointer, _store, _session_ttl_minutes, _memory
    _session_ttl_minutes = max(1, ttl // 60)
    os.environ.setdefault("REDIS_URL", redis_url)
    # Entered and never exited, and held in a global: open_memory is a generator,
    # and a collected generator gets closed, which closes the store and checkpointer.
    _memory = open_memory(redis_url, ttl, _vectorizer)
    _checkpointer, _store = await _memory.__aenter__()
    await _migrate_accounts()


# ── async helpers ─────────────────────────────────────────────────────────────

async def _load_history(session_id: str) -> list[BaseMessage]:
    try:
        cfg = {"configurable": {"thread_id": session_id}}
        t = await _checkpointer.aget_tuple(cfg)
        if t and t.checkpoint:
            return t.checkpoint.get("channel_values", {}).get("messages", [])
    except Exception:
        pass
    return []


async def _list_users() -> list[str]:
    try:
        ns_list = await _store.alist_namespaces(prefix=("user",), max_depth=2)
    except Exception:
        return []
    users = {ns[1] for ns in ns_list if len(ns) >= 2}
    return sorted(users)


async def _migrate_accounts() -> None:
    """One-time (idempotent) migration into the account store: every chat
    user_id that predates accounts gets role "user" / password "password";
    the data-librarian's existing Basic Auth credential (settings.py) is
    seeded as the first "librarian"-role account so its access doesn't
    change. Safe to run on every startup -- create_account_if_missing is a
    no-op for accounts that already exist."""
    for user_id in await _list_users():
        await create_account_if_missing(_store._redis, user_id, "password", role="user")
    await create_account_if_missing(
        _store._redis, DATA_LIBRARIAN_USERNAME, DATA_LIBRARIAN_PASSWORD, role="librarian"
    )


async def _create_session(user_id: str, session_id: str) -> None:
    """Persist a marker for a brand-new session so it shows up in the session
    picker immediately, instead of only appearing once memory extraction runs.

    Stored in its own namespace (not _user_ns) and unindexed (index=False) so
    it never competes for a slot in the unfiltered catch-all memory search.

    Idempotent: a session_id that already has a marker is left untouched.
    api_chat_message calls this on every turn (to auto-register a caller-
    picked session_id with no separate create step), so without this check an
    actively-used API session's recorded creation time would slide forward on
    every message, and _trim_sessions_by_date would never see it as old
    enough to trim no matter how long it's actually been running.
    """
    ns = _user_sessions_index_ns(user_id)
    if await _store.aget(ns, session_id) is not None:
        return
    ts = str(int(time.time()))
    await _store.aput(ns, session_id, {"session_id": session_id, "ts": ts}, index=False)


async def _delete_session(user_id: str, session_id: str) -> None:
    """Remove every trace of a session: its memory namespace, its index marker,
    its checkpointed conversation thread, its semantic-cache entries, and its
    tool-use log entries — every key this session touched under the shared
    dflyrissystemharness: prefix."""
    session_ns = _user_session_ns(user_id, session_id)
    try:
        items = await _store.asearch(session_ns, limit=1000)
    except Exception:
        items = []
    for item in items:
        await _store.aput(session_ns, item.key, None)
    await _store.aput(_user_sessions_index_ns(user_id), session_id, None)
    # Tombstone the session_id — it may still be tagged on permanent "user"-scope
    # facts/preferences/summaries in the long_term namespace (e.g. the extraction
    # summary is always scope="user" and intentionally survives deletion), and
    # without this, _list_sessions's fallback discovery would resurrect the
    # session in the picker from those stray tags alone.
    await _store.aput(
        _user_deleted_sessions_ns(user_id), session_id, {"session_id": session_id}, index=False
    )
    try:
        await _checkpointer.adelete_thread(session_id)
    except Exception:
        pass
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, lambda: _cache.delete_session(user_id, session_id))
    except Exception:
        pass
    await _delete_tool_log_for_session(_store._redis, session_id)
    # Stop the choreo workers and auditor polling it. Its streams stay as the audit trail.
    await _store._redis.srem(choreo.ACTIVE_SESSIONS_KEY, session_id)
    await _store._redis.srem(choreo.MCP_ACTIVE_SESSIONS_KEY, session_id)
    _sessions.pop(session_id, None)


async def _list_sessions(user_id: str) -> list[dict]:
    ns = _user_ns(user_id)
    try:
        all_items = await _store.asearch(ns, limit=1000)
    except Exception:
        all_items = []
    try:
        session_records = await _store.asearch(_user_sessions_index_ns(user_id), limit=1000)
    except Exception:
        session_records = []
    try:
        deleted_records = await _store.asearch(_user_deleted_sessions_ns(user_id), limit=1000)
    except Exception:
        deleted_records = []
    deleted_sids = {r.value.get("session_id") for r in deleted_records if r.value.get("session_id")}

    sessions: dict[str, dict] = {}
    for item in session_records:
        sid = item.value.get("session_id")
        if sid and sid not in deleted_sids:
            sessions[sid] = {"session_id": sid, "facts": 0, "prefs": 0, "summary": "", "ts": int(item.value.get("ts") or 0)}
    for item in all_items:
        sid = item.value.get("session_id")
        if not sid or sid in deleted_sids:
            continue
        if sid not in sessions:
            sessions[sid] = {"session_id": sid, "facts": 0, "prefs": 0, "summary": "", "ts": 0}
        key = item.key or ""
        # Sessions created before the sessions_index marker existed (or found
        # only via this fallback) have no "ts" of their own -- fall back to
        # the earliest memory entry's timestamp as a proxy creation time, so
        # trim-by-date/volume still has something to sort on.
        item_ts = int(item.value.get("ts") or 0)
        if item_ts and (not sessions[sid]["ts"] or item_ts < sessions[sid]["ts"]):
            sessions[sid]["ts"] = item_ts
        if "fact" in key:
            sessions[sid]["facts"] += 1
        elif "pref" in key:
            sessions[sid]["prefs"] += 1
        elif ("curated_summary" in key or "summary" in key) and not sessions[sid]["summary"]:
            sessions[sid]["summary"] = item.value.get("text", "")[:200]
    return sorted(sessions.values(), key=lambda s: s["session_id"])


async def _trim_sessions_by_volume(user_id: str, keep: int) -> int:
    """Delete every session for user_id except the `keep` most recently
    created ones (unknown-age sessions, ts=0, sort oldest and go first)."""
    sessions = await _list_sessions(user_id)
    sessions.sort(key=lambda s: s["ts"], reverse=True)
    stale = sessions[keep:]
    for s in stale:
        await _delete_session(user_id, s["session_id"])
    return len(stale)


async def _trim_sessions_by_date(user_id: str, older_than_days: int) -> int:
    """Delete every session for user_id with a known creation ts older than
    the cutoff. Sessions with no known ts (0) are left alone -- there's no
    evidence to judge their age by."""
    cutoff = int(time.time()) - older_than_days * 86400
    sessions = await _list_sessions(user_id)
    stale = [s for s in sessions if s["ts"] and s["ts"] < cutoff]
    for s in stale:
        await _delete_session(user_id, s["session_id"])
    return len(stale)


async def _trim_sessions(user_id: str, mode: str, value: int) -> int:
    if mode == "date":
        return await _trim_sessions_by_date(user_id, value)
    return await _trim_sessions_by_volume(user_id, value)


async def _invoke(
    user_id: str, session_id: str, user_input: str, sql_wizard: Optional[dict] = None,
    *, channel: str,
) -> tuple[str, list, dict]:
    activity: list = []
    token = _activity_log.set(activity)
    try:
        tool_mode = bool(_DFLY_TOOL_TRIGGER_RE.search(user_input))
        clean_input = _DFLY_TOOL_TRIGGER_RE.sub("", user_input).strip() if tool_mode else user_input
        assisted = bool(_DFLY_ASSISTED_TRIGGER_RE.search(clean_input))
        force_lookup = assisted and bool(_DFLY_LOOKUP_TRIGGER_RE.search(clean_input))
        clean_input = _DFLY_LOOKUP_TRIGGER_RE.sub("", _DFLY_ASSISTED_TRIGGER_RE.sub("", clean_input)).strip()
        compiled = _get_compiled(user_id) # jul 27
        cfg = {"configurable": {"thread_id": session_id, "tool_mode": tool_mode,"compiled_graph": compiled,  # <-- Pass reference here jul 27
                                 "assisted": assisted, "force_lookup": force_lookup,
                                 "sql_wizard_override": sql_wizard, "channel": channel,
                                }}
        result = await _get_compiled(user_id).ainvoke(
            {"messages": [HumanMessage(content=clean_input)], "memories": [], "knowledge": []},
            config=cfg,
        )
        last_msg = result["messages"][-1]
        reply = last_msg.content
        # cache_entry_id/shareable set by the chat() node when this turn's
        # response is in the semantic cache and the session opted in to
        # shared memory -- lets the frontend show the "add to shared memory"
        # checkbox on this specific bubble.
        cache_meta = getattr(last_msg, "additional_kwargs", {}) or {}
    finally:
        _activity_log.reset(token)
    return reply, activity, cache_meta


async def _extract_and_notify(messages, session_id: str, user_id: str) -> None:
    await extract_and_store(messages, _store, _extraction_llm, session_id, user_id, _cache, _session_ttl_minutes)
    _session(session_id).extraction_status = "complete"


async def _list_tool_schemas(role: str = "librarian") -> list[dict]:
    """Name/description/JSON-schema for every bound MCP tool -- feeds the
    'Tools Form' picker so it always reflects the real, current tool set and
    their real parameter names/types instead of a hand-maintained copy.

    `role` defaults to unrestricted ("librarian") for internal callers; the
    chat_tools_schema route passes the requesting account's real role so
    non-librarian accounts only see sql_query.
    """
    tools = filter_tools_for_role(await _get_dfly_tools(False), role)
    return [
        {"name": t.name, "description": t.description or "", "schema": t.args_schema or {}}
        for t in sorted(tools, key=lambda t: t.name)
    ]


async def _call_tool_raw(name: str, args: dict, role: str = "librarian", *, confirmed: bool = False) -> dict:
    """Invoke a bound MCP tool directly with user-supplied args, bypassing the
    LLM/graph entirely -- for the 'Tools Form' direct-call UI. Deliberately
    isolated from everything else: no message-history/checkpoint update, no
    memory extraction, no tool-use logging (that log is for hinting at prior
    *organic* LLM tool choices, not manual test calls) -- these results must
    never be treated as anything the model said or the user told it. Returns
    {"ok": True, "result": str} on success, {"ok": False, "error": str} on any
    failure (missing tool, bad args, a real tool-level exception) -- never
    raises, so the caller can always show something to the user.

    `role` defaults to unrestricted ("librarian") since most callers are the
    app's own internal metadata fetches (dataset catalog, librarian-page SQL
    preview); chat_tools_call passes the requesting account's real role so a
    non-librarian account can never reach a non-sql_query tool this way
    either, regardless of what the Tools Form UI shows it.

    `confirmed=True` is passed only by confirm_command's own handler below --
    that POST *is* the human confirmation, by construction, so the gate that
    would otherwise block a pending redis_command write must not block it
    again here, and the caller may also reach a CONFIRM_ONLY_TOOLS tool
    (sql_write) that's invisible to every other caller of this function. This
    closes a real gap, not just a hypothetical one: before this flag existed,
    every OTHER caller here (the Tools Form, the SQL wizard, the librarian
    sample-query preview/confirm routes) could run any redis_command verb --
    including a write -- with no confirmation check at all, since none of
    them go through agent.py's round loop where that check used to live
    exclusively.
    """
    tools = filter_tools_for_role(await _get_dfly_tools(False), role, include_confirm_only=confirmed)
    tool_map = {t.name: t for t in tools}
    tool = tool_map.get(name)
    if tool is None:
        return {"ok": False, "error": f"Unknown tool: {name}"}
    if not confirmed and name == "redis_command":
        confirm_msg = redis_command_confirmation_message(args)
        if confirm_msg is not None:
            return {"ok": False, "error": confirm_msg}
    try:
        raw = await tool.ainvoke(args)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    if isinstance(raw, list):
        parts = [block.get("text", "") for block in raw if isinstance(block, dict) and "text" in block]
        result = "\n".join(parts) if parts else json.dumps(raw, default=str)
    elif isinstance(raw, dict):
        result = json.dumps(raw, default=str)
    else:
        result = str(raw)
    return {"ok": True, "result": result}


async def _sql_wizard_names(sql: str, role: str) -> tuple[Optional[list[str]], Optional[str]]:
    """Run SHOW TABLES / DESCRIBE <table> directly via sql_query (bypassing the
    LLM) and pull out just the first column's values -- table names or field
    names respectively, since
    sql_query always puts the identifying name there. Returns (names, None) on
    success, (None, error) on failure -- for the upfront table/column picker
    wizard in chat() below."""
    outcome = await _call_tool_raw("sql_query", {"sql": sql}, role)
    if not outcome["ok"]:
        return None, outcome["error"]
    try:
        names = [row[0] for row in json.loads(outcome["result"])["rows"]]
    except Exception as e:
        return None, f"Couldn't parse sql_query result: {e}"
    return names, None


async def _get_sql_help(sql: str, result: str, question: str) -> str:
    """Ask the LLM about the SQL Tool's most-recent query -- a direct, isolated
    LLM call outside the graph/session pipeline (like _do_summarize), so it
    works regardless of Tool On/Off and never touches messages, memory, the
    semantic cache, or tool-use logging.
    """
    parts = [f"SQL query:\n{sql}"]
    if result:
        parts.append(f"Result:\n{result}")
    parts.append(f"Question:\n{question}")
    resp = await _ainvoke_with_retry(_llm, [
        SystemMessage(content=(
            "You help users understand and debug SQL queries run through the "
            "SQL Tool against a DragonflyDB-backed dataset (translated "
            "internally to FT.SEARCH/FT.AGGREGATE). Be brief and specific."
        )),
        HumanMessage(content="\n\n".join(parts)),
    ])
    content = resp.content
    return _truncate_at_special_token(content) if isinstance(content, str) else content


async def _list_librarian_samples() -> list[dict]:
    """Every data-librarian-confirmed question/query pair (curated=1 in the
    tool log) -- a permanent, reviewable seed set distinct from organic chat
    history, which ages out on TOOL_LOG_TTL_SECONDS. `entry_id` is the
    toollog: key's UUID suffix, used opaquely by the delete route below."""
    raw = await _store._redis.execute_command(
        "FT.SEARCH", TOOL_LOG_INDEX_NAME,
        "@curated:{1}",
        "SORTBY", "ts", "DESC",
        "RETURN", "3", "prompt", "args", "shape",
        "LIMIT", "0", "200",
        "DIALECT", "2",
    )

    def _s(v):
        return v.decode() if isinstance(v, bytes) else v

    entries = []
    rows = raw[1:]
    for i in range(0, len(rows), 2):
        key = _s(rows[i])
        fields = rows[i + 1]
        data = {_s(fields[j]): _s(fields[j + 1]) for j in range(0, len(fields), 2)}
        args = json.loads(data.get("args") or "{}")
        entries.append({
            "entry_id": key[len(TOOL_LOG_KEY_PREFIX):] if key.startswith(TOOL_LOG_KEY_PREFIX) else key,
            "prompt": data.get("prompt", ""),
            "sql": args.get("sql", ""),
            "shape": data.get("shape", ""),
        })
    return entries


async def _delete_librarian_sample(entry_id: str) -> bool:
    deleted = await _store._redis.delete(f"{TOOL_LOG_KEY_PREFIX}{entry_id}")
    return bool(deleted)


async def _fetch_tool_log_entry(entry_id: str) -> Optional[dict]:
    """The stored fields for one toollog: entry (see agent.py's _log_tool_use),
    as-is -- backs the 'view raw' link so a tool response can be inspected
    exactly as returned, with no LLM summarization in between. None if the
    entry doesn't exist (never logged, or aged out past TOOL_LOG_TTL_SECONDS)."""
    raw = await _store._redis.hgetall(f"{TOOL_LOG_KEY_PREFIX}{entry_id}")
    if not raw:
        return None

    def _s(v):
        return v.decode() if isinstance(v, bytes) else v

    data = {_s(k): _s(v) for k, v in raw.items() if not _s(k).endswith("_vector")}
    try:
        data["args"] = json.loads(data.get("args") or "{}")
    except (TypeError, ValueError):
        pass
    return data


def _sql_result_succeeded(result: dict) -> bool:
    """_call_tool_raw's {"ok": True/False} can't be trusted alone for
    sql_query: a tool-raised exception (e.g. "unknown table") comes back from
    FastMCP as a *normal-looking* text result -- 'Error calling tool
    "sql_query": ...' -- not a raised Python exception, so result["ok"] stays
    True even though the query failed. (This is a real gap in FastMCP/
    langchain_mcp_adapters's error propagation for this tool, not specific to
    this route -- the production chat loop's own _execute_and_sanitize_tool
    has the same blind spot.) A genuine sql_query success is always a JSON
    object with a "columns" key (see sql_query's documented return contract);
    anything else -- unparseable text, or JSON missing that key -- is a
    failure that must not be logged as a curated success.
    """
    if not result.get("ok"):
        return False
    try:
        parsed = json.loads(result.get("result") or "")
    except (TypeError, ValueError):
        return False
    return isinstance(parsed, dict) and "columns" in parsed


async def _fetch_dataset_catalog() -> list[dict]:
    """Every available dataset (search index), as [{"name","key_type","fields"}],
    straight from the list_search_indexes MCP tool -- no LLM involved, same
    tool the "Tools Form" UI can call manually. Feeds the dataset-picker modal
    and the data-librarian page. Returns [] on any failure (MCP not up yet,
    Dragonfly unreachable, ...) rather than raising, so callers can render an
    empty-but-not-broken picker."""
    raw = await _call_tool_raw("list_search_indexes", {})
    if not raw.get("ok"):
        return []
    try:
        datasets = json.loads(raw["result"])
    except (json.JSONDecodeError, TypeError):
        return []
    return datasets if isinstance(datasets, list) else []


async def _get_session_datasets(user_id: str, session_id: str) -> Optional[list[dict]]:
    """The dataset selection locked in for this session, or None if the picker
    hasn't been completed yet. Checks the in-process cache first, then falls
    back to the durable copy in the store (e.g. after a process restart)."""
    state = _session(session_id)
    if state.datasets is None:
        state.datasets = await load_session_datasets(_store, user_id, session_id)
    return state.datasets


async def _set_session_datasets(user_id: str, session_id: str, datasets: list[dict]) -> None:
    """Lock in a session's dataset selection -- durable (survives a process
    restart, and cleaned up automatically by _delete_session, which already
    wipes every key under this session's namespace) plus an in-process cache
    for the fast path checked on every chat turn. The cache is filled only
    after the durable write succeeds, so a failed write can't leave a session
    that looks selected until the next restart and unrestricted after it."""
    await save_session_datasets(_store, user_id, session_id, datasets)
    _session(session_id).datasets = datasets


async def _get_session_shared_memory(user_id: str, session_id: str) -> Optional[bool]:
    """Whether this session opted in to shared memory, or None if that
    choice hasn't been locked in yet (mirrors _get_session_datasets)."""
    state = _session(session_id)
    if state.shared_memory is not None:
        return state.shared_memory
    try:
        item = await _store.aget(_user_session_ns(user_id, session_id), _SESSION_SHARED_MEMORY_KEY)
    except Exception:
        item = None
    state.shared_memory = item.value.get("enabled") if item and item.value else None
    return state.shared_memory


async def _set_session_shared_memory(user_id: str, session_id: str, enabled: bool) -> None:
    await _store.aput(
        _user_session_ns(user_id, session_id),
        _SESSION_SHARED_MEMORY_KEY,
        {"enabled": enabled},
        index=False,
    )
    _session(session_id).shared_memory = enabled


async def _answer_memory_recall(user_id: str, session_id: str) -> str:
    """Deterministic, LLM-free answer for "what do you know about me?"-style
    questions (see _CATCHALL_PATTERNS) -- reads straight from the store instead
    of relying on the model to faithfully report injected memories, which it's
    been observed to ignore in favor of a canned "I don't have access to
    personal information..." refusal even when relevant facts were right there
    in its system prompt. Cross-session (unlike _do_summarize's curated
    summary, which is deliberately scoped to just the current session).
    """
    ns = _user_ns(user_id)
    session_ns = _user_session_ns(user_id, session_id)
    try:
        lt_items = await _store.asearch(ns, limit=1000)
    except Exception:
        return "I couldn't reach memory storage just now — please try again."
    try:
        sess_items = await _store.asearch(session_ns, limit=1000)
    except Exception:
        sess_items = []

    seen_keys = set()
    facts, prefs, topics = [], [], []
    for r in list(lt_items) + list(sess_items):
        if r.key in seen_keys:
            continue
        seen_keys.add(r.key)
        text = r.value.get("text", "")
        if not text:
            continue
        key = r.key or ""
        if "fact" in key:
            facts.append(text)
        elif "pref" in key or "edit" in key:
            prefs.append(text)
        elif "topic" in key:
            topics.append(text)

    if not (facts or prefs or topics):
        return "I don't have anything stored about you yet — nothing's been saved to memory so far."

    parts = []
    if facts:  parts.append("Facts:\n" + "\n".join(f"- {f}" for f in facts))
    if prefs:  parts.append("Preferences:\n" + "\n".join(f"- {p}" for p in prefs))
    if topics: parts.append("Topics you've asked about:\n" + "\n".join(f"- {t}" for t in topics))
    return "Here's what I have stored about you:\n\n" + "\n\n".join(parts)


async def _do_summarize(user_id: str, session_id: str) -> dict:
    activity: list = []
    ns = _user_ns(user_id)
    session_ns = _user_session_ns(user_id, session_id)
    activity.append(_log("SUMMARIZE_SEARCH", f"Gathering memories for session {session_id[:8]}…"))
    try:
        lt_items = await _store.asearch(ns, limit=1000)
    except Exception as e:
        activity.append(_log("SUMMARIZE_ERROR", f"Store search failed: {e}"))
        return {"summary": "", "activity": activity}
    try:
        sess_items = await _store.asearch(session_ns, limit=1000)
    except Exception:
        sess_items = []

    # User-scoped items tagged with this session + all session-namespace items.
    lt_session_items = [r for r in lt_items if r.value.get("session_id") == session_id]
    all_session_items = lt_session_items + list(sess_items)
    facts  = [r.value["text"] for r in all_session_items if "fact"  in (r.key or "")]
    prefs  = [r.value["text"] for r in all_session_items if "pref"  in (r.key or "") or "edit" in (r.key or "")]
    topics = [r.value["text"] for r in all_session_items if "topic" in (r.key or "")]
    activity.append(_log("SUMMARIZE_FOUND", f"Retrieved {len(all_session_items)} entries",
                         f"{len(facts)} facts · {len(prefs)} preferences · {len(topics)} topics"))

    if not all_session_items:
        activity.append(_log("SUMMARIZE_EMPTY", "No memories found for this session yet"))
        return {"summary": "(No memories stored for this session yet.)", "activity": activity}

    sections = []
    if facts:   sections.append("Facts:\n"             + "\n".join(f"- {f}" for f in facts))
    if prefs:   sections.append("Preferences:\n"       + "\n".join(f"- {p}" for p in prefs))
    if topics:  sections.append("Topics of interest:\n" + "\n".join(f"- {t}" for t in topics))

    activity.append(_log("SUMMARIZE_LLM", f"Sending {len(all_session_items)} entries to {LLM_MODEL}"))
    resp = await _ainvoke_with_retry(_llm, [
        SystemMessage(content=(
            "You are a memory summarization assistant. Given extracted memory entries "
            "about a user, write a clear, concise, readable summary of what is known "
            "about them. Be specific and factual."
        )),
        HumanMessage(content=(
            "Construct a comprehensive summary of what is known about this user "
            "based on the following extracted memories:\n\n" + "\n\n".join(sections)
        )),
    ])
    summary_text = _truncate_at_special_token(resp.content) if isinstance(resp.content, str) else resp.content
    if isinstance(summary_text, str):
        _, summary_text = _split_think_block(summary_text)
    ts = str(int(time.time()))
    key = f"{session_id}_curated_summary_{ts}"
    await _store.aput(ns, key, {"text": summary_text, "session_id": session_id, "ts": ts, "type": "curated_summary"})
    activity.append(_log("SUMMARIZE_STORED", "Curated summary stored", f"key: …{key[-24:]}"))
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(
        None,
        lambda: _cache.refresh_catchall_cache(session_id, user_id, summary_text, _CATCHALL_PATTERNS),
    )
    activity.append(_log("SUMMARIZE_CACHED", "Summary cached for all catch-all queries"))
    activity.append(_log("SUMMARIZE_DONE", "Summary complete"))
    return {"summary": summary_text, "activity": activity}


async def _fetch_topk_data() -> list[dict]:
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    day_str   = now.strftime("%Y%m%d")
    month_str = now.strftime("%Y%m")
    year_str  = now.strftime("%Y")

    sections = [
        ("Lifetime",           "Sessions", TOPK_SESSION_KEY),
        ("Lifetime",           "Users",    TOPK_USER_KEY),
        (f"Today {day_str}",   "Sessions", f"topk:tokens:session:day:{day_str}"),
        (f"Today {day_str}",   "Users",    f"topk:tokens:user:day:{day_str}"),
        (f"Month {month_str}", "Sessions", f"topk:tokens:session:month:{month_str}"),
        (f"Month {month_str}", "Users",    f"topk:tokens:user:month:{month_str}"),
        (f"Year {year_str}",   "Sessions", f"topk:tokens:session:year:{year_str}"),
        (f"Year {year_str}",   "Users",    f"topk:tokens:user:year:{year_str}"),
    ]

    pipe = _store._redis.pipeline(transaction=False)
    for _, _, key in sections:
        pipe.execute_command("TOPK.LIST", key, "WITHCOUNT")
    raw = await pipe.execute(raise_on_error=False)

    results = []
    for (scope, dimension, key), items in zip(sections, raw):
        rows = []
        if isinstance(items, list):
            for i in range(0, len(items), 2):
                elem  = items[i]
                count = items[i + 1] if i + 1 < len(items) else 0
                if elem is not None:
                    rows.append({"entry": elem, "tokens": int(count or 0)})
        results.append({"scope": scope, "dimension": dimension, "key": key, "rows": rows})
    return results


async def _list_facts_and_prefs(user_id: str) -> list[dict]:
    ns = _user_ns(user_id)
    try:
        lt_items = await _store.asearch(ns, limit=1000)
    except Exception:
        lt_items = []

    results = []
    for item in lt_items:
        key = item.key or ""
        if "summary" in key:
            continue
        if "fact" in key:
            entry_type = "fact"
        elif "pref" in key:
            entry_type = "pref"
        else:
            continue
        text = item.value.get("text", "")
        if text:
            results.append({"key": key, "text": text, "type": entry_type, "scope": "user"})

    # Enumerate all session namespaces for this user.
    try:
        sess_ns_list = await _store.alist_namespaces(prefix=("user", user_id, "session"), max_depth=4)
    except Exception:
        sess_ns_list = []

    for sess_ns_tuple in sess_ns_list:
        if len(sess_ns_tuple) < 4:
            continue
        sid = sess_ns_tuple[3]
        sess_ns = ("user", user_id, "session", sid)
        try:
            sess_items = await _store.asearch(sess_ns, limit=1000)
        except Exception:
            continue
        for item in sess_items:
            key = item.key or ""
            if "summary" in key:
                continue
            if "fact" in key:
                entry_type = "fact"
            elif "pref" in key or "edit" in key:
                entry_type = "pref"
            else:
                continue
            text = item.value.get("text", "")
            if text:
                results.append({"key": key, "text": text, "type": entry_type,
                                 "scope": "session", "session_id": sid})
    return results


async def _update_memory_entry(user_id: str, key: str, text: str,
                               scope: str = "user", session_id: str = None) -> None:
    ns = _user_session_ns(user_id, session_id) if scope == "session" and session_id else _user_ns(user_id)
    try:
        existing = await _store.aget(ns, key)
    except Exception:
        existing = None
    value = dict(existing.value) if existing and existing.value else {}
    value["text"] = text
    await _store.aput(ns, key, value)


def _user_junk_ns(user_id: str) -> tuple[str, ...]:
    return ("user", user_id, "junk")


def _user_deleted_sessions_ns(user_id: str) -> tuple[str, ...]:
    """Tombstones for explicitly-deleted sessions — kept separate from the
    sessions_index marker so _list_sessions can tell "deleted" apart from
    "never had a marker" (e.g. a session created via the CLI, which is
    legitimately discovered via its long_term facts instead).
    """
    return ("user", user_id, "deleted_sessions")


async def _delete_memory_entry(user_id: str, key: str,
                               scope: str = "user", session_id: str = None) -> None:
    ns = _user_session_ns(user_id, session_id) if scope == "session" and session_id else _user_ns(user_id)
    junk_ns = _user_junk_ns(user_id)
    try:
        existing = await _store.aget(ns, key)
    except Exception:
        existing = None
    if existing and existing.value:
        value = dict(existing.value)
        value["_deleted_from"] = ".".join(ns)
        await _store.aput(junk_ns, key, value)
    await _store.aput(ns, key, None)


async def _delete_memory_entries_bulk(user_id: str, items: list[dict]) -> None:
    junk_ns = _user_junk_ns(user_id)
    for item in items:
        key = item["key"]
        scope = item.get("scope", "user")
        sid = item.get("session_id")
        ns = _user_session_ns(user_id, sid) if scope == "session" and sid else _user_ns(user_id)
        try:
            existing = await _store.aget(ns, key)
        except Exception:
            existing = None
        if existing and existing.value:
            value = dict(existing.value)
            value["_deleted_from"] = ".".join(ns)
            await _store.aput(junk_ns, key, value)
        await _store.aput(ns, key, None)


async def _add_memory_entry(user_id: str, entry_type: str, text: str) -> str:
    ns = _user_ns(user_id)
    ts = str(int(time.time()))
    key = f"manual_{entry_type}_{ts}_0"
    await _store.aput(ns, key, {"text": text, "ts": ts, "type": entry_type})
    return key


# ── Bottle routes ─────────────────────────────────────────────────────────────

app = bottle.Bottle()
# Pages live in views/*.tpl; looked up by absolute path so the app runs from any cwd.
bottle.TEMPLATE_PATH.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "views"))


def _require_login(fn):
    """HTTP Basic Auth gate for every /u/<user_id>/... route: the supplied
    credentials must both be valid *and* name this exact user_id -- a
    distinct realm per user_id means switching to another user's URL forces
    a fresh browser prompt instead of silently resending cached creds for a
    different account. No cookies/sessions involved, matching this app's
    identity-in-the-URL design (see mcp/.../tools/help.py)."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user_id = kwargs.get("user_id")
        auth = request.auth
        if not auth or auth[0] != user_id or run_async(verify_login(_store._redis, *auth)) is None:
            response.status = 401
            response.set_header("WWW-Authenticate", f'Basic realm="DragonflyDB Agent: {user_id}"')
            return "Authentication required"
        return fn(*args, **kwargs)
    return wrapper


def _require_api_key(fn):
    """Bearer-token gate for the JSON API routes: the key must be the live key
    of the exact user_id in the URL. No WWW-Authenticate header on the 401 --
    that header negotiates Basic auth in a browser, which is the wrong thing to
    ask of a programmatic caller that just sent (or forgot) a bearer token."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user_id = kwargs.get("user_id")
        header = request.headers.get("Authorization", "")
        key = header[7:].strip() if header.startswith("Bearer ") else ""
        if not key or run_async(verify_api_key(_store._redis, user_id, key)) is None:
            response.status = 401
            response.content_type = "application/json"
            return json.dumps({
                "error": "Send this account's API key as: Authorization: Bearer <key>. "
                         "Mint one with POST /u/<user_id>/api/key (password auth)."
            })
        return fn(*args, **kwargs)
    return wrapper


def _require_role(role: str):
    """HTTP Basic Auth gate requiring valid credentials for *some* account
    with the given role -- used for /librarian/*, which (unlike /u/<user_id>/
    routes) isn't scoped to one specific user_id in its URL."""
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            auth = request.auth
            if not auth or run_async(verify_login(_store._redis, *auth)) != role:
                response.status = 401
                response.set_header("WWW-Authenticate", 'Basic realm="Data Librarian"')
                return "Authentication required"
            return fn(*args, **kwargs)
        return wrapper
    return decorator


@app.route("/", method="GET")
def index():
    users = run_async(_list_users())
    return bottle.template("user_picker", users=users, pw=request.query.get("pw"))


@app.route("/user/new", method="POST")
def user_new():
    user_id = (request.forms.get("user_id") or "").strip()
    if not user_id or not _USER_ID_RE.match(user_id):
        redirect("/")
    password = request.forms.get("password") or ""
    role = request.forms.get("role") or "user"
    if role not in ("user", "librarian"):
        role = "user"
    if password:
        # No-op if the account already exists -- this form doubles as both
        # "create a new account" (password/role apply) and "resume an
        # existing one" (they're ignored; the actual login challenge happens
        # on the next request, to /u/<user_id>/).
        run_async(create_account_if_missing(_store._redis, user_id, password, role=role))
    redirect(f"/u/{user_id}/")


@app.route("/user/password/change", method="POST")
def user_password_change():
    """Doesn't rely on cached Basic Auth (this page isn't gated) -- verifies
    current_password itself via set_password before writing a new one."""
    user_id = (request.forms.get("user_id") or "").strip()
    current_password = request.forms.get("current_password") or ""
    new_password = request.forms.get("new_password") or ""
    ok = bool(user_id and new_password) and run_async(
        set_password(_store._redis, user_id, current_password, new_password)
    )
    redirect(f"/?pw={'ok' if ok else 'err'}")


@app.route("/u/<user_id>/", method="GET")
@_require_login
def session_picker(user_id):
    sessions = run_async(_list_sessions(user_id))
    return bottle.template("session_picker", user_id=user_id, sessions=sessions)


@app.route("/u/<user_id>/session/new", method="POST")
@_require_login
def session_new(user_id):
    session_id = str(uuid.uuid4())
    run_async(_create_session(user_id, session_id))
    redirect(f"/u/{user_id}/chat/{session_id}")


@app.route("/u/<user_id>/session/select", method="POST")
@_require_login
def session_select(user_id):
    session_id = (request.forms.get("session_id") or "").strip()
    redirect(f"/u/{user_id}/chat/{session_id}" if session_id else f"/u/{user_id}/")


@app.route("/u/<user_id>/session/delete", method="POST")
@_require_login
def session_delete(user_id):
    session_id = (request.forms.get("session_id") or "").strip()
    if session_id:
        run_async(_delete_session(user_id, session_id))
    redirect(f"/u/{user_id}/")


@app.route("/u/<user_id>/session/trim", method="POST")
@_require_login
def session_trim(user_id):
    mode = request.forms.get("mode") or "volume"
    try:
        value = int(request.forms.get("value") or 0)
    except ValueError:
        value = 0
    if value > 0 and mode in ("volume", "date"):
        run_async(_trim_sessions(user_id, mode, value))
    redirect(f"/u/{user_id}/")


@app.route("/u/<user_id>/chat/<session_id>", method="GET")
@_require_login
def chat_page(user_id, session_id):
    state = _session(session_id)
    if state.messages is None:
        state.messages = list(run_async(_load_history(session_id)))
    history = [
        {"role": "user" if isinstance(m, HumanMessage) else "assistant", "content": m.content,
         "cache": (getattr(m, "additional_kwargs", None) or {}).get("cache"),
         "path": (getattr(m, "additional_kwargs", None) or {}).get("path")}
        for m in state.messages
    ]
    # A forgotten (or expired) entry loses its brain icon on reload.
    cached = [h for h in history if h["cache"] and h["cache"].get("entry_id")]
    if cached:
        pipe = _cache._index.client.pipeline(transaction=False)
        for h in cached:
            pipe.exists(f"{_cache.name}:{h['cache']['entry_id']}")
        for h, exists in zip(cached, pipe.execute()):
            if not exists:
                h["cache"] = None
    return bottle.template(
        "chat", user_id=user_id, session_id=session_id, history=history, json=json,
        tool_json_nudge_enabled=_tool_json_nudge_enabled, tool_json_nudge_text=TOOL_JSON_NUDGE_TEXT,
    )


@app.route("/u/<user_id>/chat/<session_id>/datasets", method="GET")
@_require_login
def chat_datasets(user_id, session_id):
    """Full dataset catalog for the picker modal -- list_search_indexes called
    directly, no LLM involved."""
    response.content_type = "application/json"
    return json.dumps(run_async(_fetch_dataset_catalog()))


@app.route("/u/<user_id>/chat/<session_id>/dataset_selection", method="GET")
@_require_login
def chat_dataset_selection(user_id, session_id):
    """The session's locked-in dataset selection (and shared-memory opt-in),
    or {"datasets": null} if the picker hasn't been completed yet -- the chat
    page uses this to decide whether to show the modal on load."""
    response.content_type = "application/json"
    datasets = run_async(_get_session_datasets(user_id, session_id))
    shared_memory = run_async(_get_session_shared_memory(user_id, session_id)) or False
    return json.dumps({"datasets": datasets, "shared_memory": shared_memory})


@app.route("/u/<user_id>/chat/<session_id>/select_datasets", method="POST")
@_require_login
def chat_select_datasets(user_id, session_id):
    """Lock in the session's dataset selection, plus its shared-memory
    opt-in (a boolean from the same modal -- see the dataset-picker JS).
    Idempotent once set -- a session's selection never changes, so a repeat
    call just echoes back what was already chosen instead of erroring."""
    response.content_type = "application/json"
    body = request.json or {}
    status, result = run_async(_lock_in_datasets(
        user_id, session_id, body.get("datasets"), bool(body.get("shared_memory")),
    ))
    response.status = status
    return json.dumps(result)


async def _lock_in_datasets(
    user_id: str, session_id: str, names, shared_memory: bool,
) -> tuple[int, dict]:
    """Save a session's dataset selection and shared-memory opt-in to
    Dragonfly, for the browser picker (chat_select_datasets) and the API's
    "datasets" request field alike. `names` is a non-empty list of dataset
    names, or "all" for every dataset that exists right now -- an index built
    later is not added. Idempotent once set: a session's selection never
    changes, so a repeat call echoes back what was already chosen, marked
    already_set. Returns (HTTP status, JSON body)."""
    if names != "all" and (not isinstance(names, list) or not names
                           or not all(isinstance(n, str) for n in names)):
        return 400, {"ok": False, "error": 'datasets must be a non-empty list of dataset names, or "all"'}

    existing = await _get_session_datasets(user_id, session_id)
    if existing is not None:
        existing_shared = await _get_session_shared_memory(user_id, session_id) or False
        return 200, {"ok": True, "datasets": existing, "shared_memory": existing_shared, "already_set": True}

    catalog = await _fetch_dataset_catalog()
    if names == "all":
        chosen = catalog
    else:
        by_name = {ds.get("name"): ds for ds in catalog}
        chosen = [by_name[n] for n in names if n in by_name]
    if not chosen:
        return 400, {"ok": False, "error": "none of the given datasets exist"}
    # Shared memory first: the dataset selection is what marks the session as
    # set up (see the existing-selection check above), so if either write
    # fails the caller can retry and both get written.
    try:
        await _set_session_shared_memory(user_id, session_id, shared_memory)
        await _set_session_datasets(user_id, session_id, chosen)
    except Exception as e:
        return 503, {"ok": False, "error": f"couldn't save the selection to Dragonfly: {e}"}
    return 200, {"ok": True, "datasets": chosen, "shared_memory": shared_memory}


async def _handle_chat_turn(
    user_id: str, session_id: str, user_input: str, sql_wizard: Optional[dict] = None,
    *, channel: str,
) -> dict:
    """One completed chat turn, shared by the browser route (chat_message) and
    the choreo-dispatched API door (handle_api_request). Runs entirely as a
    single coroutine on _loop -- every caller reaches it through run_async from
    its own request thread -- so everything in here awaits directly. A
    run_async(...) call in this body would hand work to _loop and then block
    _loop's only thread waiting for it, deadlocking every session on the app,
    not just this one.

    `channel` rides into the graph's system prompt (see build_web_graph's chat
    node) so a browser-specific aside like "click the Tools Form button" never
    reaches a caller with no browser at all -- DFLY_TOOL_SYSTEM_NOTE's own
    history is why this is a required keyword, not a convenience default that's
    easy to forget."""
    try:
        reply, activity, cache_meta = await _invoke(
            user_id, session_id, user_input, sql_wizard=sql_wizard, channel=channel,
        )
    except Exception as e:
        # Never let this escape uncaught: Bottle's default error page isn't
        # JSON, but the frontend always does `await r.json()` on this route's
        # response -- an uncaught exception here doesn't just fail the turn,
        # it throws a JSON-parse error in the browser that shows up as a
        # confusing raw "unexpected token" bubble instead of a real message.
        #
        # outcome="error" here, specifically, not just a friendly reply: every
        # exception that reaches this branch is a genuine infrastructure
        # failure (a connection reset mid-turn, a Dragonfly hiccup) -- the
        # model declining to answer (an ambiguous tool-mode question, a
        # deflection) is already handled as an ordinary successful return from
        # _invoke, never as a raised exception. So there is no legitimate case
        # here that should read as "ok", and a caller (or the auditor) that
        # only checks `outcome` would otherwise see a real backend failure
        # dressed up as a normal completed turn.
        print(f"[chat_message] request failed: {e}", flush=True)
        return {
            "outcome": "error",
            "error": str(e),
            "reply": "Sorry, I hit a temporary error and couldn't respond. Please try again.",
            "activity": [_log("ERROR", "Request failed", str(e))],
            "turn": _session(session_id).turns,
            "extraction_triggered": False,
            "extraction_every": EXTRACTION_EVERY_N,
        }

    if cache_meta.get("wizard"):
        # Table/column picker needs input before this turn can resolve -- not
        # a completed turn, so nothing is appended to session history or the
        # turn counter. The frontend shows this as a modal instead of a chat
        # bubble and resubmits with sql_wizard filled in once answered (see
        # the sql_wizard_override handling in chat()).
        return {
            "outcome": "ok",
            "reply": reply,
            "activity": activity,
            "path": cache_meta.get("path", ""),
            "wizard": cache_meta["wizard"],
            "turn": _session(session_id).turns,
            "extraction_triggered": False,
            "extraction_every": EXTRACTION_EVERY_N,
        }

    stored_input = _DFLY_LOOKUP_TRIGGER_RE.sub("", _DFLY_ASSISTED_TRIGGER_RE.sub("", _DFLY_TOOL_TRIGGER_RE.sub("", user_input))).strip()
    state = _session(session_id)
    reply_kwargs = {"cache": cache_meta["cache"]} if cache_meta.get("cache") else {}
    if cache_meta.get("path"):
        reply_kwargs["path"] = cache_meta["path"]
    if state.messages is None:
        state.messages = []
    state.messages += [HumanMessage(content=stored_input),
                       AIMessage(content=reply, additional_kwargs=reply_kwargs)]
    state.turns += 1
    turn = state.turns
    extraction_triggered = False

    # Re-arm the idle fallback on every turn, not just the first: schedule() is
    # an upsert on the job_id, so each turn pushes the same job's due time
    # further out and it only ever fires after the session has been quiet for
    # the whole interval. An explicit End Session cancels it instead (see
    # _end_session_cleanup).
    await scheduler.schedule(
        _store._redis,
        f"idle_consolidate:{user_id}:{session_id}",
        "idle_consolidate",
        time.time() + SESSION_IDLE_CONSOLIDATE_SECONDS,
        {"user_id": user_id, "session_id": session_id},
    )

    if turn % EXTRACTION_EVERY_N == 0:
        # Only hand extraction the messages since the last run, not the whole
        # session -- reprocessing everything every time was the reason
        # extraction kept getting slower as a session went on (see settings.py
        # EXTRACTION_CHUNK_BUDGET comment). The marker advances inside the
        # claim, before the background task even starts: that way a second
        # periodic extraction firing before this one finishes can't re-claim
        # the same range, and neither can the idle-consolidate job's own claim.
        new_messages = _claim_session_tail(session_id)

        state.extraction_status = "pending"
        state.pending_extraction = asyncio.run_coroutine_threadsafe(
            _extract_and_notify(new_messages, session_id, user_id),
            _loop,
        )
        activity.append(_log(
            "EXTRACT_TRIGGER",
            f"Background memory extraction scheduled (turn {turn})",
            f"Extracting from {len(new_messages)} message(s) new since the last extraction",
        ))
        extraction_triggered = True

    resp_payload = {
        "outcome": "ok",
        "reply": reply,
        "activity": activity,
        "path": cache_meta.get("path", ""),
        "turn": turn,
        "extraction_triggered": extraction_triggered,
        "extraction_every": EXTRACTION_EVERY_N,
    }
    if cache_meta.get("shareable") and cache_meta.get("cache_entry_id"):
        resp_payload["cache_entry_id"] = cache_meta["cache_entry_id"]
    if cache_meta.get("cache"):
        resp_payload["cache"] = cache_meta["cache"]
    if cache_meta.get("tool_log_refs"):
        resp_payload["tool_log_refs"] = cache_meta["tool_log_refs"]
    if cache_meta.get("lookup_question"):
        resp_payload["lookup_question"] = cache_meta["lookup_question"]
    if cache_meta.get("tokens"):
        resp_payload["tokens"] = cache_meta["tokens"]
    return resp_payload


async def handle_api_request(fields: dict) -> None:
    """Run one dequeued request stream entry and publish its answer. This is
    what choreo's cg_agent worker calls in place of the direct dispatch the API
    route used to do.

    The worker task runs on _loop, so _handle_chat_turn is still reached as a
    single coroutine on that one loop -- which is why the in-process
    _sessions state it mutates stay correct now that a
    worker rather than the request thread is what calls it.

    The handler publishes rather than the worker because only this layer knows
    the real outcome and the shape of the payload.
    """
    started_at = time.time()
    session_id = fields["session_id"]
    actor = fields["actor"]
    raw_wizard = fields.get("sql_wizard") or ""
    sql_wizard = json.loads(raw_wizard) if raw_wizard else None
    if TOOL_CALL_STDOUT_LOG:
        print(f"\n\n[handle_api_request] raw sql_wizard field off the stream: {raw_wizard!r} "
              f"-> parsed: {sql_wizard!r} (request fields: {sorted(fields.keys())})\n", flush=True)
    try:
        reply_dict = await _handle_chat_turn(
            actor, session_id, fields["prompt"], sql_wizard=sql_wizard, channel=fields["channel"],
        )
    except Exception as e:
        # _handle_chat_turn catches its own errors, so reaching here means
        # something below that net broke. Answer the waiting caller in exactly
        # the shape its own error branch returns, so the caller cannot tell the
        # difference, and then re-raise anyway: the deliberate consequence is
        # that the caller is served while the entry stays unacked in cg_agent's
        # pending-entries list for later failure analysis.
        await choreo.publish_response(
            _store._redis, fields, outcome="error", timeout_s=REQUEST_TIMEOUT_S,
            reply="Sorry, I hit a temporary error and couldn't respond. Please try again.",
            activity=[_log("ERROR", "Request failed", str(e))],
            turn=_session(session_id).turns,
            extraction_triggered=False,
            extraction_every=EXTRACTION_EVERY_N,
            error=str(e),
            started_at=started_at,
        )
        raise
    # _handle_chat_turn now reports its own real outcome ("error" for a caught
    # infrastructure failure, "ok" otherwise) instead of this layer assuming
    # "ok" unconditionally -- popped out rather than left in reply_dict, since
    # publish_response already takes outcome as its own keyword and **reply_dict
    # also carrying one would collide with it.
    outcome = reply_dict.pop("outcome", "ok")
    await choreo.publish_response(
        _store._redis, fields, outcome=outcome, timeout_s=REQUEST_TIMEOUT_S, started_at=started_at, **reply_dict
    )


@app.route("/u/<user_id>/chat/<session_id>/message", method="POST")
@_require_login
def chat_message(user_id, session_id):
    response.content_type = "application/json"
    body = request.json or {}
    user_input = (body.get("input") or "").strip()
    if not user_input:
        return json.dumps({"error": "empty input"})
    sql_wizard = body.get("sql_wizard")
    # A browser session is served only once its dataset selection is saved in
    # Dragonfly -- the chat page disables input until then, but that is the
    # browser's doing, not a guarantee. (The API door has no picker and stays
    # unrestricted.)
    if run_async(_get_session_datasets(user_id, session_id)) is None:
        response.status = 409
        return json.dumps({"error": "Pick this session's datasets before sending messages."})
    # Submit and return at once rather than holding this request open for the
    # whole turn: the same choreo workers that serve the API door run it, and
    # the browser polls chat_result below. A dropped connection or a reloaded
    # page then loses nothing -- the request_id fetches the answer back.
    try:
        request_id = run_async(choreo.submit_request(
            _store._redis, session_id=session_id, channel="browser", actor=user_id,
            prompt=user_input, sql_wizard=sql_wizard,
        ))
    except Exception as e:
        response.status = 502
        return json.dumps({"error": f"could not submit the request: {e}"})
    return json.dumps({"request_id": request_id})


@app.route("/u/<user_id>/chat/<session_id>/result/<request_id>", method="GET")
@_require_login
def chat_result(user_id, session_id, request_id):
    """The browser's twin of api_chat_result: the full reply chat_message used
    to return inline (activity, cache, wizard, ...), or {"status": "pending"}
    while no answer is stored under this request_id."""
    response.content_type = "application/json"
    try:
        doc = run_async(choreo.get_response(_store._redis, session_id, request_id))
    except Exception as e:
        response.status = 502
        return json.dumps({"status": "pending", "error": f"could not reach Dragonfly: {e}"})
    return json.dumps(doc if doc is not None else {"status": "pending"})


@app.route("/u/<user_id>/api/chat/<session_id>", method="POST")
@_require_api_key
def api_chat_message(user_id, session_id):
    """The same turn the browser route runs, for programmatic callers: Bearer
    key instead of Basic auth, a tool_mode boolean instead of the #DFLY-TOOL-ON
    sentinel the browser UI types, and no separate create step for a new
    session_id. Everything past that is a choreo round-trip -- the turn is
    submitted to this session's request stream and the answer is waited for on
    its reply list -- and the worker on the other end calls the same
    _handle_chat_turn the browser route calls directly, so role scoping and
    tool filtering are identical to the browser path.

    Both the answer and the timeout carry the `request_id` this turn was
    submitted under, because it is the only handle on a turn whose caller lost
    the connection while blocked -- api_chat_result below takes it back."""
    response.content_type = "application/json"
    body = request.json or {}
    user_input = (body.get("input") or "").strip()
    if not user_input:
        response.status = 400
        return json.dumps({"error": "empty input"})
    original_input = user_input
    if body.get("tool_mode") and body.get("assisted"):
        response.status = 400
        return json.dumps({"error": 'send "tool_mode" or "assisted", not both'})
    if body.get("assisted") and not _DFLY_ASSISTED_TRIGGER_RE.search(user_input):
        user_input = f"{user_input} {DFLY_ASSISTED_TRIGGER}"
    if body.get("tool_mode") and not _DFLY_TOOL_TRIGGER_RE.search(user_input):
        # Match the browser's sendMessage() exactly: the sentinel plus, if
        # this deployment turned it on, the same JSON-faking-model nudge --
        # otherwise a model that needs that nudge gets less help through the
        # API than through the browser for the identical setting.
        nudge = f" {TOOL_JSON_NUDGE_TEXT}" if _tool_json_nudge_enabled else ""
        user_input = f"{user_input}{nudge} #DFLY-TOOL-ON"
    # Same rule as the browser route: a session is served only once its
    # dataset selection is saved. An API session has no picker, so the
    # selection rides on the request -- required on the first one, optional
    # (and checked against the saved selection) after that.
    requested = body.get("datasets")
    if requested is not None:
        status, selection = run_async(_lock_in_datasets(
            user_id, session_id, requested, bool(body.get("shared_memory")),
        ))
        if status != 200:
            response.status = status
            return json.dumps({"error": selection["error"]})
        if selection.get("already_set") and requested != "all":
            saved = sorted(ds.get("name") for ds in selection["datasets"])
            if sorted(set(requested)) != saved:
                response.status = 409
                return json.dumps({"error": f"this session's datasets are already set to {saved} and can't change"})
    elif run_async(_get_session_datasets(user_id, session_id)) is None:
        response.status = 409
        return json.dumps({"error": (
            'This session has no dataset selection yet. Send "datasets": [<dataset names>] '
            'or "datasets": "all" with this request.'
        )})
    sql_wizard = body.get("sql_wizard")
    if TOOL_CALL_STDOUT_LOG:
        print(f"\n\n[api_chat_message] sql_wizard from request body: {sql_wizard!r} "
              f"(raw body keys: {sorted(body.keys())})\n", flush=True)
    # Everything from here on talks to Dragonfly over this door's own round
    # trip (submit, then block on the reply) rather than through
    # _handle_chat_turn's already-hardened try/except -- that one only wraps
    # the worker's call into _invoke, on the other side of the stream, not this
    # request's own path to and from it. Uncaught, a transient connection
    # hiccup here -- more exposed than most calls in this app, since it spans
    # the whole turn's wall-clock time, not one round-trip -- would reach
    # Bottle's own catchall and return its plain HTML error page, which the
    # same reasoning _handle_chat_turn's docstring already gives for that
    # function applies here just as much: this route's every other reply is
    # JSON, and a caller that always does response.json() gets a parse error
    # instead of a readable one.
    try:
        run_async(_create_session(user_id, session_id))
        request_id = run_async(choreo.submit_request(
            _store._redis, session_id=session_id, channel="api", actor=user_id,
            prompt=user_input, sql_wizard=sql_wizard,
        ))
    except Exception as e:
        response.status = 502
        return json.dumps({"error": f"could not submit the request: {e}"})
    try:
        turn = run_async(choreo.wait_for_response(
            _store._redis, session_id, request_id, timeout=REQUEST_TIMEOUT_S
        ))
    except Exception as e:
        # The request was accepted (request_id exists) before this failed, so
        # -- same as the ordinary timeout case just below -- the turn may
        # still complete; the id is the caller's only way to ever check.
        response.status = 502
        return json.dumps({
            "request_id": request_id,
            "status": "pending",
            "error": f"lost the connection while waiting for a response: {e}. "
                     f"The turn may still complete -- check back with GET "
                     f".../api/chat/{session_id}/result/{request_id}.",
        })
    if turn is None:
        response.status = 504
        return json.dumps({
            "request_id": request_id,
            "status": "pending",
            "error": (
                f"no response within {REQUEST_TIMEOUT_S}s; the request may still complete -- "
                "retry is not safe without a new request_id, but this request_id's eventual "
                f"response, if any, is recorded in {choreo.response_stream_key(session_id)}"
            ),
        })
    out = {
        "input": original_input,
        "request_id": request_id,
        "status": turn.get("outcome", "ok"),
        "reply": turn.get("reply"),
    }
    if turn.get("wizard"):
        out["wizard"] = turn["wizard"]
    if turn.get("lookup_question"):
        out["lookup_question"] = turn["lookup_question"]
    if turn.get("error"):
        out["error"] = turn["error"]
    return json.dumps(out)


@app.route("/u/<user_id>/api/chat/<session_id>/result/<request_id>", method="GET")
@_require_api_key
def api_chat_result(user_id, session_id, request_id):
    """Non-destructive, repeatable lookup of a turn submitted through the POST
    route above -- for a caller whose connection dropped while it was blocked
    and now wants to know whether the turn it already paid for ever completed.

    Same field names as that route's own answer (minus `input`, which is the
    caller's own text and lives in the request stream, not the response), so
    one parser handles either. A `pending` status here is "no answer stored
    under this request_id", which covers both a turn still running and a
    request_id that was never submitted (see choreo.get_response)."""
    response.content_type = "application/json"
    try:
        doc = run_async(choreo.get_response(_store._redis, session_id, request_id))
    except Exception as e:
        response.status = 502
        return json.dumps({"request_id": request_id, "status": "pending",
                            "error": f"could not reach Dragonfly: {e}"})
    if doc is None:
        return json.dumps({"request_id": request_id, "status": "pending"})
    out = {
        "request_id": request_id,
        "status": doc.get("outcome", "ok"),
        "reply": doc.get("reply"),
    }
    if doc.get("wizard"):
        out["wizard"] = doc["wizard"]
    if doc.get("lookup_question"):
        out["lookup_question"] = doc["lookup_question"]
    if doc.get("error"):
        out["error"] = doc["error"]
    return json.dumps(out)


@app.route("/u/<user_id>/api/chat/<session_id>/confirm_command", method="POST")
@_require_api_key
def confirm_command(user_id, session_id):
    """The human confirmation step a redis_command write, an unrecognized
    redis_command verb, or a sql_query INSERT/UPDATE is gated behind (see
    agent.py's redis_command_confirmation_message / sql_query_confirmation_message):
    the chat model has no tool binding that reaches this route, so only a
    caller who read the pending command/query out of a chat reply and chose
    to send it here, verbatim, can make it actually run.

    `tool` defaults to "redis_command" so every existing caller's
    {"command", "args"} body, with no "tool" field at all, is unaffected.
    `tool: "sql_query"` takes {"args": {"sql": ...}} instead and actually
    invokes the sql_write tool -- sql_query itself can never write, by
    construction (see mcp/src/dfly_mcp/tools/sql.py) -- logged under the name
    "sql_query" so the tool-log hint system stays keyed on the one tool name
    a model can ever propose.

    Runs it for real via the same direct-call path as the Tools Form
    (_call_tool_raw, with confirmed=True so its own gate doesn't block this
    exact call a second time), so role scoping still applies. SQL writes are
    librarian-only -- checked explicitly here, not left to filter_tools_for_role
    alone, so a non-librarian gets a clear refusal instead of a generic
    "Unknown tool: sql_write"."""
    response.content_type = "application/json"
    body = request.json or {}
    tool = (body.get("tool") or "redis_command").strip()
    role = run_async(get_user_role(_store._redis, user_id))

    if tool == "redis_command":
        command = (body.get("command") or "").strip()
        if not command:
            response.status = 400
            return json.dumps({"error": "command must not be empty"})
        args = {"command": command, "args": body.get("args")}
        log_prompt = command
        invoke_name = "redis_command"
    elif tool == "sql_query":
        if role != "librarian":
            response.status = 403
            return json.dumps({"error": "SQL writes require a librarian account."})
        sql = ((body.get("args") or {}).get("sql") or "").strip()
        if not sql:
            response.status = 400
            return json.dumps({"error": "sql must not be empty"})
        args = {"sql": sql}
        log_prompt = sql
        invoke_name = "sql_write"
    else:
        response.status = 400
        return json.dumps({"error": f"unknown or ungated tool: {tool}"})

    run_async(count_op(_store._redis, f"direct:api:confirm_command:{invoke_name}"))
    result = run_async(_call_tool_raw(invoke_name, args, role=role, confirmed=True))
    run_async(_log_tool_use(
        _store._redis, _vectorizer, user_id, session_id, tool, args,
        result["ok"], None if result["ok"] else result.get("error"), log_prompt,
        "Explicitly confirmed via POST .../confirm_command.", result=result.get("result") or result.get("error"),
    ))
    return json.dumps(result)


@app.route("/u/<user_id>/api/key", method="POST")
@_require_login
def api_key_generate(user_id):
    """Password-gated, not key-gated: minting a key is account management, like
    changing the password, so a leaked key can't mint its own successor."""
    response.content_type = "application/json"
    return json.dumps({"api_key": run_async(generate_api_key(_store._redis, user_id))})


@app.route("/u/<user_id>/api/key/revoke", method="POST")
@_require_login
def api_key_revoke(user_id):
    response.content_type = "application/json"
    run_async(revoke_api_key(_store._redis, user_id))
    return json.dumps({"ok": True})


@app.route("/u/<user_id>/chat/<session_id>/share_entry", method="POST")
@_require_login
def chat_share_entry(user_id, session_id):
    """The inline 'add to shared memory' checkbox on an assistant bubble --
    only reachable when that session opted in (chat_select_datasets) and the
    turn came back with a cache_entry_id (see the chat() node). Ownership is
    still verified here (mark_shared checks the entry's own user_id/session_id)
    so this can't be used to share someone else's private cache entry."""
    response.content_type = "application/json"
    if not (run_async(_get_session_shared_memory(user_id, session_id)) or False):
        response.status = 403
        return json.dumps({"ok": False, "error": "this session did not opt in to shared memory"})
    body = request.json or {}
    entry_id = (body.get("entry_id") or "").strip()
    if not entry_id:
        response.status = 400
        return json.dumps({"ok": False, "error": "entry_id is required"})
    ok = _cache.mark_shared(entry_id, True, user_id=user_id, session_id=session_id)
    if not ok:
        response.status = 404
        return json.dumps({"ok": False, "error": "entry not found or not owned by this session"})
    return json.dumps({"ok": True})


@app.route("/u/<user_id>/chat/<session_id>/forget_entry", method="POST")
@_require_login
def chat_forget_entry(user_id, session_id):
    """The Forget button beside the brain icon under a cached reply: deletes
    that semantic cache entry so the same question gets a fresh answer next
    time. Only the entry's owner can forget it (forget() checks user_id)."""
    response.content_type = "application/json"
    entry_id = ((request.json or {}).get("entry_id") or "").strip()
    if not entry_id:
        response.status = 400
        return json.dumps({"ok": False, "error": "entry_id is required"})
    if not _cache.forget(entry_id, user_id):
        response.status = 404
        return json.dumps({"ok": False, "error": "entry not found or not yours to forget"})
    # A Forget on a reply that was a cache hit is the user calling that hit
    # wrong; the report counts these against the window's hits.
    status = "hit" if (request.json or {}).get("status") == "hit" else "stored"
    run_async(count_op(_store._redis, f"cache_forget:{status}"))
    return json.dumps({"ok": True})


@app.route("/u/<user_id>/chat/<session_id>/mcp_rebuild", method="POST")
@_require_login
def chat_mcp_rebuild(user_id, session_id):
    # On-demand rebuild of the dfly-mcp venv + restart -- normal tool calls
    # reuse the already-built binary and never rebuild on their own.
    response.content_type = "application/json"
    try:
        output = run_async(rebuild_dfly_mcp())
        return json.dumps({"ok": True, "output": output})
    except Exception as e:
        print(f"[chat_mcp_rebuild] request failed: {e}", flush=True)
        return json.dumps({"ok": False, "error": str(e)})


def _sql_wizard_columns(user_id: str, session_id: str, table: str) -> dict:
    """Shared by the browser and API column-picker routes: stateless (doesn't
    touch the graph/session), the actual choice only gets validated+applied
    when submitted back via sql_wizard on the chat routes."""
    if not table:
        return {"error": "missing table"}
    selected_datasets = run_async(_get_session_datasets(user_id, session_id))
    dataset_names = [ds.get("name") for ds in (selected_datasets or []) if ds.get("name")]
    if dataset_names and table not in dataset_names:
        return {"error": dataset_unavailable_message(table, dataset_names)}
    try:
        role = run_async(get_user_role(_store._redis, user_id))
        names, error = run_async(_sql_wizard_names(f"DESCRIBE {table}", role))
    except Exception as e:
        print(f"[_sql_wizard_columns] request failed: {e}", flush=True)
        return {"error": str(e)}
    if error:
        return {"error": error}
    return {"columns": names or []}


@app.route("/u/<user_id>/chat/<session_id>/sql_wizard/columns", method="GET")
@_require_login
def chat_sql_wizard_columns(user_id, session_id):
    response.content_type = "application/json"
    table = (request.query.get("table") or "").strip()
    return json.dumps(_sql_wizard_columns(user_id, session_id, table))


@app.route("/u/<user_id>/api/chat/<session_id>/sql_wizard/columns", method="GET")
@_require_api_key
def api_sql_wizard_columns(user_id, session_id):
    """Same picker data as chat_sql_wizard_columns, for programmatic callers
    that only hold the API key and never logged in with the account password."""
    response.content_type = "application/json"
    table = (request.query.get("table") or "").strip()
    return json.dumps(_sql_wizard_columns(user_id, session_id, table))


@app.route("/u/<user_id>/chat/<session_id>/tools_schema", method="GET")
@_require_login
def chat_tools_schema(user_id, session_id):
    response.content_type = "application/json"
    try:
        role = run_async(get_user_role(_store._redis, user_id))
        return json.dumps({"tools": run_async(_list_tool_schemas(role))})
    except Exception as e:
        print(f"[chat_tools_schema] request failed: {e}", flush=True)
        return json.dumps({"tools": [], "error": str(e)})


@app.route("/u/<user_id>/chat/<session_id>/tools_call", method="POST")
@_require_login
def chat_tools_call(user_id, session_id):
    response.content_type = "application/json"
    body = request.json or {}
    name = (body.get("name") or "").strip()
    args = body.get("args") if isinstance(body.get("args"), dict) else {}
    if not name:
        return json.dumps({"ok": False, "error": "No tool name provided"})
    selected_datasets = run_async(_get_session_datasets(user_id, session_id))
    dataset_names = [ds.get("name") for ds in (selected_datasets or []) if ds.get("name")]
    scope_error = check_dataset_scope(name, args, dataset_names)
    if scope_error is not None:
        return json.dumps({"ok": False, "error": scope_error})
    try:
        run_async(count_op(_store._redis, f"direct:browser:tools_form:{name}"))
        role = run_async(get_user_role(_store._redis, user_id))
        return json.dumps(run_async(_call_tool_raw(name, args, role)))
    except Exception as e:
        print(f"[chat_tools_call] request failed: {e}", flush=True)
        return json.dumps({"ok": False, "error": str(e)})


@app.route("/u/<user_id>/chat/<session_id>/tool_log/<entry_id>", method="GET")
@_require_login
def chat_tool_log(user_id, session_id, entry_id):
    """'View raw' target: exactly what one MCP tool call returned, read from its
    toollog: hash with no LLM summarization or re-execution, so the agent's
    summary can be checked against its source."""
    entry = run_async(_fetch_tool_log_entry(entry_id))
    args_json = json.dumps(entry["args"], indent=2, default=str) if entry and isinstance(entry.get("args"), dict) else ""
    return bottle.template(
        "tool_log",
        entry=entry,
        args_json=args_json,
        chat_url=f"/u/{user_id}/chat/{session_id}",
        ttl_days=TOOL_LOG_TTL_SECONDS // 86400,
    )


@app.route("/u/<user_id>/chat/<session_id>/sql_help", method="POST")
@_require_login
def chat_sql_help(user_id, session_id):
    response.content_type = "application/json"
    body = request.json or {}
    sql = (body.get("sql") or "").strip()
    question = (body.get("question") or "").strip()
    result = body.get("result") or ""
    if not sql or not question:
        return json.dumps({"ok": False, "error": "Missing sql or question"})
    try:
        run_async(count_op(_store._redis, "direct:browser:sql_help"))
        answer = run_async(_get_sql_help(sql, result, question))
        return json.dumps({"ok": True, "answer": answer})
    except Exception as e:
        print(f"[chat_sql_help] request failed: {e}", flush=True)
        return json.dumps({"ok": False, "error": str(e)})


@app.route("/u/<user_id>/chat/<session_id>/summarize", method="POST")
@_require_login
def chat_summarize(user_id, session_id):
    response.content_type = "application/json"
    try:
        run_async(count_op(_store._redis, "direct:browser:summarize"))
        return json.dumps(run_async(_do_summarize(user_id, session_id)))
    except Exception as e:
        # Same reasoning as chat_message: the frontend always does
        # `await r.json()` here too, so an uncaught exception becomes a
        # confusing JSON-parse error in the browser instead of a real message.
        print(f"[chat_summarize] request failed: {e}", flush=True)
        return json.dumps({
            "summary": "",
            "activity": [_log("SUMMARIZE_ERROR", "Request failed", str(e))],
        })


async def _flag_exemplar(user_id: str, session_id: str, text: str) -> None:
    key = f"{EXEMPLAR_KEY_PREFIX}{session_id}"
    field = uuid.uuid4().hex
    value = json.dumps({
        "text": text,
        "user_id": user_id,
        "session_id": session_id,
        "flagged_at": int(time.time()),
    })
    await _store._redis.hset(key, field, value)


@app.route("/u/<user_id>/chat/<session_id>/flag_exemplar", method="POST")
@_require_login
def flag_exemplar(user_id, session_id):
    response.content_type = "application/json"
    try:
        text = ((request.json or {}).get("text") or "").strip()
        if not text:
            response.status = 400
            return json.dumps({"ok": False, "error": "no text provided"})
        run_async(_flag_exemplar(user_id, session_id, text))
        return json.dumps({"ok": True})
    except Exception as e:
        print(f"[flag_exemplar] request failed: {e}", flush=True)
        response.status = 500
        return json.dumps({"ok": False, "error": str(e)})


@app.route("/u/<user_id>/chat/<session_id>/extraction-status", method="GET")
@_require_login
def extraction_status(user_id, session_id):
    response.content_type = "application/json"
    state = _session(session_id)
    status = state.extraction_status
    if status == "complete":
        state.extraction_status = None
        return json.dumps({"status": "complete"})
    return json.dumps({"status": status or "idle"})


@app.route("/topk", method="GET")
def topk_page():
    sections = run_async(_fetch_topk_data())
    return bottle.template("topk", sections=sections)


@app.route("/u/<user_id>/facts", method="GET")
@_require_login
def facts_page(user_id):
    entries = run_async(_list_facts_and_prefs(user_id))
    user_facts = [e for e in entries if e["type"] == "fact" and e["scope"] == "user"]
    user_prefs = [e for e in entries if e["type"] == "pref" and e["scope"] == "user"]
    sess_entries = [e for e in entries if e["scope"] == "session"]
    sess_groups: dict[str, list] = {}
    for e in sess_entries:
        sess_groups.setdefault(e["session_id"], []).append(e)
    sess_groups_list = [{"session_id": sid, "entries": items}
                        for sid, items in sorted(sess_groups.items())]
    return bottle.template("facts", user_id=user_id,
                           facts=user_facts, prefs=user_prefs,
                           sess_groups=sess_groups_list, json=json)


@app.route("/u/<user_id>/facts/update", method="POST")
@_require_login
def facts_update(user_id):
    response.content_type = "application/json"
    body = request.json or {}
    key = (body.get("key") or "").strip()
    text = (body.get("text") or "").strip()
    scope = (body.get("scope") or "user").strip()
    session_id = (body.get("session_id") or "").strip() or None
    if not key or not text:
        return json.dumps({"ok": False, "error": "missing key or text"})
    run_async(_update_memory_entry(user_id, key, text, scope, session_id))
    return json.dumps({"ok": True})


@app.route("/u/<user_id>/facts/delete", method="POST")
@_require_login
def facts_delete(user_id):
    response.content_type = "application/json"
    body = request.json or {}
    key = (body.get("key") or "").strip()
    scope = (body.get("scope") or "user").strip()
    session_id = (body.get("session_id") or "").strip() or None
    if not key:
        return json.dumps({"ok": False, "error": "missing key"})
    run_async(_delete_memory_entry(user_id, key, scope, session_id))
    return json.dumps({"ok": True})


@app.route("/u/<user_id>/facts/delete_bulk", method="POST")
@_require_login
def facts_delete_bulk(user_id):
    response.content_type = "application/json"
    body = request.json or {}
    items = body.get("items") or []
    if not isinstance(items, list) or not items:
        return json.dumps({"ok": False, "error": "missing or empty items"})
    items = [i for i in items if isinstance(i, dict) and i.get("key")]
    if not items:
        return json.dumps({"ok": False, "error": "no valid items"})
    run_async(_delete_memory_entries_bulk(user_id, items))
    return json.dumps({"ok": True})


@app.route("/u/<user_id>/facts/add", method="POST")
@_require_login
def facts_add(user_id):
    response.content_type = "application/json"
    body = request.json or {}
    entry_type = (body.get("type") or "").strip()
    text = (body.get("text") or "").strip()
    if not text or entry_type not in ("fact", "pref"):
        return json.dumps({"ok": False, "error": "missing or invalid fields"})
    key = run_async(_add_memory_entry(user_id, entry_type, text))
    return json.dumps({"ok": True, "key": key})


async def _extract_session_tail(user_id: str, session_id: str) -> None:
    """Extract whatever of a session hasn't been extracted yet -- everything
    after the extracted_upto watermark -- and advance that watermark
    past it.

    Three unrelated callers compete for this slice: an explicit end (via
    _end_session_cleanup), the idle-consolidate scheduler job that fires when a
    session goes quiet without ever being ended, and chat_message's periodic
    extraction. _claim_session_tail is what makes whichever ones lose the race
    no-ops instead of second passes over the same messages. The claim completes
    before the await for that reason: a slow extraction must not leave its own
    range still claimable.
    """
    messages = _claim_session_tail(session_id)
    if not messages:
        return
    await extract_and_store(messages, _store, _extraction_llm, session_id, user_id, _cache, _session_ttl_minutes)


async def _handle_idle_consolidate(payload: dict) -> None:
    """Scheduler handler for the "idle_consolidate" kind: a session that went
    quiet for SESSION_IDLE_CONSOLIDATE_SECONDS without anyone pressing End
    Session still gets its tail extracted.

    A session with no in-memory messages is the normal, expected
    outcome, not an error -- the process restarted since its last turn, so
    there is nothing in memory left to consolidate. An ended session is still
    there, but its tail is already claimed, so this finds nothing new.
    """
    session_id = payload.get("session_id") or ""
    state = _sessions.get(session_id)
    if state is None or state.messages is None:
        return
    await _extract_session_tail(payload.get("user_id") or "", session_id)


def _end_session_cleanup(user_id: str, session_id: str) -> None:
    """Final memory extraction + summarization for an ended session, run off
    the request thread (see chat_end) so nothing waits on it.

    Waits out any in-flight periodic extraction first — running our own
    extract_and_store concurrently with it would race the same dedup
    read-then-write against the store and could double-store facts.
    """
    state = _session(session_id)
    pending, state.pending_extraction = state.pending_extraction, None
    if pending is not None:
        pending.result(timeout=600)

    # The explicit end has now done the work the idle fallback exists to cover,
    # so drop the scheduled job before it can fire redundantly later.
    run_async(scheduler.cancel(_store._redis, f"idle_consolidate:{user_id}:{session_id}"))

    # Only the messages since the last (now-finished) periodic extraction --
    # everything before that was already covered, so reprocessing the whole
    # session here again would just redo that work for nothing.
    run_async(_extract_session_tail(user_id, session_id))
    run_async(_do_summarize(user_id, session_id))
    # The session's in-memory history, turn count and extraction watermark are
    # deliberately kept. The tab's pagehide beacon lands here on every reload,
    # not just on close, so the session is often still live: dropping the
    # history let a turn finishing after this point, or a reload rebuilding it
    # from a mid-turn checkpoint, leave a partial or duplicated history behind.
    # Only _delete_session discards them.
    state.extraction_status = None


@app.route("/u/<user_id>/chat/<session_id>/end", method="POST")
@_require_login
def chat_end(user_id, session_id):
    # Cleanup runs in the background: the caller is either the "End Session"
    # button, which must return to the session picker immediately rather than
    # block on final extraction/summarization, or a sendBeacon fired as the
    # tab/window unloads, which gets no time to wait for a response at all.
    threading.Thread(target=_end_session_cleanup, args=(user_id, session_id), daemon=True).start()
    response.content_type = "application/json"
    return json.dumps({"status": "scheduled"})


@app.route("/librarian", method="GET")
@_require_role("librarian")
def librarian_page():
    """A static shell; its data loads client-side from /librarian/datasets."""
    return bottle.template("librarian")


@app.route("/librarian/datasets", method="GET")
@_require_role("librarian")
def librarian_datasets():
    response.content_type = "application/json"
    catalog = run_async(_fetch_dataset_catalog())
    descriptions = run_async(get_dataset_descriptions(_store))
    for ds in catalog:
        ds["description"] = descriptions.get(ds.get("name"), "")
    return json.dumps(catalog)


@app.route("/librarian/datasets/<name>", method="POST")
@_require_role("librarian")
def librarian_save_description(name):
    response.content_type = "application/json"
    body = request.json or {}
    run_async(set_dataset_description(_store, name, body.get("description") or ""))
    return json.dumps({"ok": True})


@app.route("/librarian/shared", method="GET")
@_require_role("librarian")
def librarian_shared():
    """Every cache entry currently in the shared-memory pool -- populated by
    users checking 'Add to shared memory' on their own chat turns (see
    chat_share_entry). No dataset filter here: the librarian curates the
    whole pool."""
    response.content_type = "application/json"
    return json.dumps(_cache.list_shared())


@app.route("/librarian/shared/<entry_id>", method="POST")
@_require_role("librarian")
def librarian_update_shared_response(entry_id):
    response.content_type = "application/json"
    body = request.json or {}
    new_response = body.get("response")
    if not new_response or not new_response.strip():
        response.status = 400
        return json.dumps({"ok": False, "error": "response must not be empty"})
    ok = _cache.update_response(entry_id, new_response.strip())
    if not ok:
        response.status = 404
        return json.dumps({"ok": False, "error": "entry not found"})
    return json.dumps({"ok": True})


@app.route("/librarian/shared/<entry_id>/unshare", method="POST")
@_require_role("librarian")
def librarian_unshare(entry_id):
    """Pull an entry back out of the shared pool. No ownership check (unlike
    chat_share_entry) -- this is an admin action already gated by Basic Auth,
    and the entry itself is untouched in its original session either way."""
    response.content_type = "application/json"
    ok = _cache.mark_shared(entry_id, False)
    if not ok:
        response.status = 404
        return json.dumps({"ok": False, "error": "entry not found"})
    return json.dumps({"ok": True})


@app.route("/librarian/sample_queries", method="GET")
@_require_role("librarian")
def librarian_list_sample_queries():
    response.content_type = "application/json"
    return json.dumps(run_async(_list_librarian_samples()))


@app.route("/librarian/sample_queries/preview", method="POST")
@_require_role("librarian")
def librarian_preview_sample_query():
    """Run a candidate SQL query for real via the actual sql_query tool, same
    as the 'Tools Form' direct-call path -- no logging here (see
    _call_tool_raw), this is just letting the librarian see the real result
    before deciding whether to confirm it into history."""
    response.content_type = "application/json"
    body = request.json or {}
    sql = (body.get("sql") or "").strip()
    if not sql:
        response.status = 400
        return json.dumps({"ok": False, "error": "sql must not be empty"})
    return json.dumps(run_async(_call_tool_raw("sql_query", {"sql": sql})))


@app.route("/librarian/sample_queries/confirm", method="POST")
@_require_role("librarian")
def librarian_confirm_sample_query():
    """Re-run the query for real (never trust a stale preview -- the data or
    the SQL text may have changed since) and only log it as a curated example
    if it actually succeeds right now. Logging an unverified query as a
    "success" would corrupt exactly the signal resolve_shape()/
    _correlate_sql_hits() depend on."""
    response.content_type = "application/json"
    body = request.json or {}
    prompt = (body.get("prompt") or "").strip()
    sql = (body.get("sql") or "").strip()
    if not prompt or not sql:
        response.status = 400
        return json.dumps({"ok": False, "error": "prompt and sql are both required"})
    result = run_async(_call_tool_raw("sql_query", {"sql": sql}))
    if not _sql_result_succeeded(result):
        error = result.get("error") or result.get("result") or "query failed"
        return json.dumps({"ok": False, "error": error})
    try:
        shape = run_async(log_librarian_sample(_store._redis, _vectorizer, prompt, sql))
    except Exception as e:
        response.status = 400
        return json.dumps({"ok": False, "error": f"Ran successfully but couldn't record a shape: {e}"})
    return json.dumps({"ok": True, "shape": shape, "result": result.get("result")})


@app.route("/librarian/sample_queries/<entry_id>/delete", method="POST")
@_require_role("librarian")
def librarian_delete_sample_query(entry_id):
    response.content_type = "application/json"
    ok = run_async(_delete_librarian_sample(entry_id))
    if not ok:
        response.status = 404
        return json.dumps({"ok": False, "error": "entry not found"})
    return json.dumps({"ok": True})


@app.route("/librarian/knowledge", method="GET")
@_require_role("librarian")
def librarian_list_knowledge():
    response.content_type = "application/json"
    async def _list():
        items = await _store.asearch(_system_knowledge_ns("curated"), limit=200)
        entries = [{
            "entry_id": item.key,
            "title": item.value.get("title", ""),
            "text": item.value.get("text", ""),
            "domain": item.value.get("domain", ""),
            "kind": item.value.get("kind", ""),
            "ts": item.value.get("ts", 0),
        } for item in items]
        entries.sort(key=lambda e: e["ts"], reverse=True)
        return entries
    return json.dumps(run_async(_list()))


@app.route("/librarian/knowledge/add", method="POST")
@_require_role("librarian")
def librarian_add_knowledge():
    response.content_type = "application/json"
    body = request.json or {}
    title = (body.get("title") or "").strip()
    text = (body.get("text") or "").strip()
    domain = (body.get("domain") or "").strip()
    kind = (body.get("kind") or "").strip()
    if not title or not text or kind not in ("rule", "fact"):
        response.status = 400
        return json.dumps({"ok": False, "error": "title, text, and a valid kind (rule/fact) are required"})
    user_id = request.auth[0]
    async def _add():
        entry_id = f"curated_{int(time.time() * 1000)}"
        await _store.aput(_system_knowledge_ns("curated"), entry_id, {
            "text": text, "title": title, "domain": domain, "kind": kind,
            "source": f"librarian:{user_id}", "ts": time.time(),
        })
        if kind == "rule":
            invalidate_static_knowledge_block()
        # facts need no invalidation -- they're searched live every turn, so
        # nothing about them is cached the way the rules block is.
    run_async(_add())
    return json.dumps({"ok": True})


@app.route("/librarian/knowledge/<entry_id>/delete", method="POST")
@_require_role("librarian")
def librarian_delete_knowledge(entry_id):
    response.content_type = "application/json"
    async def _delete():
        existing = await _store.aget(_system_knowledge_ns("curated"), entry_id)
        if existing is None:
            return False
        await _store.aput(_system_knowledge_ns("curated"), entry_id, None)
        # Invalidate unconditionally -- cheaper than looking up the deleted
        # entry's kind first just to decide whether it mattered.
        invalidate_static_knowledge_block()
        return True
    ok = run_async(_delete())
    if not ok:
        response.status = 404
        return json.dumps({"ok": False, "error": "entry not found"})
    return json.dumps({"ok": True})


@app.route("/librarian/report", method="GET")
@_require_role("librarian")
def librarian_report():
    """report.build_report over the last `days` days, plus the optional LLM
    recommendations when `ai=1`. The window is capped at TOOL_LOG_TTL_SECONDS
    (a year): audit documents older than that have expired, so a longer
    window would show nothing more.

    Every report is saved for good (report.save_report) and comes back with
    `saved`: its id and creation time. `save=0` skips that, for callers that
    only want one section (librarian_cli.py storage)."""
    response.content_type = "application/json"
    try:
        days = min(TOOL_LOG_TTL_SECONDS // 86400, max(1, int(request.query.get("days") or 7)))
    except ValueError:
        days = 7
    with_ai = request.query.get("ai") == "1"
    save = request.query.get("save") != "0"
    created_by = request.auth[0]  # bottle's request isn't reachable from the loop thread _run runs on

    async def _run():
        result = await report.build_report(_store._redis, days, abandon_after_s=REQUEST_TIMEOUT_S)
        if with_ai:
            result["recommendations"] = await report.recommend(_llm, result)
        if save:
            result["saved"] = await report.save_report(
                _store._redis, result, days=days, ai=with_ai, created_by=created_by)
        return result

    try:
        return json.dumps(run_async(_run()), default=str)
    except Exception as e:
        response.status = 502
        return json.dumps({"error": f"report failed: {type(e).__name__}: {e}"})


@app.route("/librarian/reports", method="GET")
@_require_role("librarian")
def librarian_list_reports():
    """Saved reports, newest first, without their bodies (`limit`, default 50)."""
    response.content_type = "application/json"
    try:
        limit = min(500, max(1, int(request.query.get("limit") or 50)))
    except ValueError:
        limit = 50
    return json.dumps(run_async(report.list_reports(_store._redis, limit)))


@app.route("/librarian/reports/<report_id>", method="GET")
@_require_role("librarian")
def librarian_get_report(report_id):
    """One saved report: {id, created_at, created_by, days, ai, report}."""
    response.content_type = "application/json"
    doc = run_async(report.get_report(_store._redis, report_id))
    if doc is None:
        response.status = 404
        return json.dumps({"error": "report not found"})
    return json.dumps(doc, default=str)


@app.route("/librarian/decisions", method="GET")
@_require_role("librarian")
def librarian_list_decisions():
    """Every (tool, shape) pair the decision ledger has recorded as trusted
    (agent.py's _record_decision).

    SCAN rather than KEYS * -- this runs against the same live Dragonfly the
    chat path is using, and KEYS would block it while walking the whole
    keyspace for what is a handful of keys under one prefix.

    The shape_key is parsed back off the end of the Redis key because that hash
    is how the UI addresses an entry for reset; the hash is a digest of (tool,
    shape) with no reverse lookup, so there's nowhere else to get it from.
    """
    response.content_type = "application/json"

    def _s(v):
        return v.decode() if isinstance(v, bytes) else v

    async def _list():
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

    return json.dumps(run_async(_list()))


@app.route("/librarian/decisions/<shape_key>/reset", method="POST")
@_require_role("librarian")
def librarian_reset_decision(shape_key):
    """Drop one ledger entry.

    This forgets only the ledger's projection of the signal, not the signal
    itself -- the tool-log entries the count is derived from are untouched. If
    the underlying pattern is still genuinely succeeding, the next successful
    call for that shape re-crosses TOOL_LOG_CONFIDENT_COUNT and recreates the
    entry through the same write hook in agent.py's _log_tool_use. That is
    intended: a decision is earned from evidence, so clearing it can only ever
    mean "make it prove itself again", never "suppress it".
    """
    response.content_type = "application/json"
    deleted = run_async(_store._redis.delete(f"{DECISION_KEY_PREFIX}{shape_key}"))
    if not deleted:
        response.status = 404
        return json.dumps({"ok": False, "error": "entry not found"})
    return json.dumps({"ok": True})


@app.route("/librarian/scheduler/jobs", method="GET")
@_require_role("librarian")
def librarian_list_scheduler_jobs():
    """Every job record scheduler.py holds, soonest-due first.

    SCAN rather than KEYS * for the same reason librarian_list_decisions gives:
    this shares the live Dragonfly the chat path is using, and KEYS would block
    it walking the whole keyspace for a handful of keys under one prefix.

    Ascending run_at, deliberately unlike the Decisions card's most-recent-first
    ordering. A decision is a thing that happened, so recency ranks it; a job is
    a thing that has not happened yet, so "what fires next" is the question this
    list exists to answer.

    The job_id is parsed back off the key because the hash doesn't store it and
    it's how the UI addresses a row for cancel.
    """
    response.content_type = "application/json"

    def _s(v):
        return v.decode() if isinstance(v, bytes) else v

    async def _list():
        jobs = []
        async for raw_key in _store._redis.scan_iter(match=f"{SCHEDULER_JOB_KEY_PREFIX}*", count=200):
            key = _s(raw_key)
            data = {_s(k): _s(v) for k, v in (await _store._redis.hgetall(key)).items()}
            if not data:
                continue
            jobs.append({
                "job_id": key[len(SCHEDULER_JOB_KEY_PREFIX):],
                "kind": data.get("kind", ""),
                "status": data.get("status", ""),
                "attempts": int(data.get("attempts") or 0),
                "run_at": float(data.get("run_at") or 0),
                "created_at": float(data.get("created_at") or 0),
                "last_error": data.get("last_error", ""),
            })
        jobs.sort(key=lambda j: j["run_at"])
        return jobs

    return json.dumps(run_async(_list()))


@app.route("/librarian/scheduler/jobs/<job_id>/cancel", method="POST")
@_require_role("librarian")
def librarian_cancel_scheduler_job(job_id):
    """Drop one job off the due set and delete its record. Cancelling a job
    that already ran or never existed is not an error (see scheduler.cancel),
    so this always reports ok -- the UI's only job is to make the row go away.
    """
    response.content_type = "application/json"
    run_async(scheduler.cancel(_store._redis, job_id))
    return json.dumps({"ok": True})


@app.route("/librarian/sessions/users", method="GET")
@_require_role("librarian")
def librarian_session_users():
    response.content_type = "application/json"
    return json.dumps(run_async(_list_users()))


@app.route("/librarian/sessions/trim", method="POST")
@_require_role("librarian")
def librarian_sessions_trim():
    """Trim sessions for one user_id, or every user when user_id is blank --
    same keep-N-by-volume/keep-N-days-by-date semantics as a user's own
    Sessions page (session_trim above), just fanned out across users."""
    response.content_type = "application/json"
    body = request.json or {}
    user_id = (body.get("user_id") or "").strip()
    mode = body.get("mode") or "volume"
    try:
        value = int(body.get("value") or 0)
    except (TypeError, ValueError):
        value = 0
    if value <= 0 or mode not in ("volume", "date"):
        response.status = 400
        return json.dumps({"ok": False, "error": "value must be a positive integer and mode must be 'volume' or 'date'"})
    targets = [user_id] if user_id else run_async(_list_users())
    deleted = {}
    for uid in targets:
        n = run_async(_trim_sessions(uid, mode, value))
        if n:
            deleted[uid] = n
    return json.dumps({"ok": True, "deleted": deleted, "total": sum(deleted.values())})


# ── threading WSGI server (stdlib only — no extra deps) ───────────────────────

class _ThreadingWSGIServer(socketserver.ThreadingMixIn, WSGIServer):
    daemon_threads = True


# ── entry point ───────────────────────────────────────────────────────────────

def parse_args():
    import argparse
    p = argparse.ArgumentParser(description="Bottle web UI for DragonflyDB conversational agent")
    p.add_argument(
        "-U", "--uri", default=build_redis_url(),
        help="DragonflyDB connection URI, e.g. redis://host:6379 or "
             "rediss://user:pass@host:6385 for TLS (default: %(default)s)",
    )
    p.add_argument("--threshold",      type=float, default=CACHE_DISTANCE_THRESHOLD)
    p.add_argument("--ttl",            type=int,   default=SESSION_TTL_SECONDS, help="Session TTL in seconds")
    p.add_argument("--web-port",       type=int,   default=WEB_PORT)
    p.add_argument(
        "--tool-json-nudge", action=argparse.BooleanOptionalAction, default=TOOL_JSON_NUDGE_ENABLED,
        help="Append a 'use the tool, don't fake JSON' nudge to the message when Tool "
        "On is toggled in the web UI. Helps models that fake tool calls as plain-text "
        "JSON; unnecessary for models with solid native tool-calling, so it's model-"
        "dependent whether to enable this (default: %(default)s).",
    )
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    _tool_json_nudge_enabled = args.tool_json_nudge

    redis_url = args.uri
    host, port, username, password, use_tls = parse_dragonfly_uri(redis_url)

    print(f"Loading embedding model {EMBEDDING_MODEL}…")
    _vectorizer = HFTextVectorizer(model=EMBEDDING_MODEL)

    _cache = build_semantic_cache(_vectorizer, redis_url, args.threshold, overwrite=True)
    # Two instances at two temperatures -- chat wants natural variety,
    # extraction wants deterministic JSON (settings.py's LLM_TEMPERATURE_CHAT
    # vs LLM_TEMPERATURE_EXTRACTION). This used to be one _llm at the chat
    # temperature, reused for extraction too, so every extraction pass ran
    # hotter than intended; the CLI entry point had the same bug in the
    # other direction (one instance at the extraction temperature reused for
    # chat) -- both are fixed the same way: one object per purpose.
    _common_llm_kwargs = build_llm_kwargs()
    _llm = ChatOpenAI(temperature=LLM_TEMPERATURE_CHAT, **_common_llm_kwargs)
    _extraction_llm = ChatOpenAI(temperature=LLM_TEMPERATURE_EXTRACTION, **_common_llm_kwargs)

    _configure_dfly_mcp(host, port, username, password, use_tls)

    print(f"Connecting to cache/datastore at {host}:{port} ({'TLS' if use_tls else 'plaintext'})…")
    run_async(_startup(redis_url, args.ttl))
    print("Ready.")

    # Deliberately not through run_async: that blocks on .result(timeout=600)
    # waiting for the coroutine to finish, and this one never finishes by
    # design. Handing it straight to the background loop is the only way to
    # start a service-lifetime task from this thread.
    asyncio.run_coroutine_threadsafe(
        scheduler.run_forever(_store._redis, {"idle_consolidate": _handle_idle_consolidate}, SCHEDULER_POLL_INTERVAL_SECONDS),
        _loop,
    )
    # run_agent_worker awaits each handler call inline before reading its next
    # entry, so one worker task serializes every API-door turn through a single
    # coroutine -- a regression from the direct-call path, where each concurrent
    # caller got its own independently-scheduled coroutine on the same loop.
    # choreo's own scaling story (proposal §7.4) is more consumer names in the
    # same group, not a smarter single worker, so that's what restores it here.
    for i in range(API_WORKER_COUNT):
        asyncio.run_coroutine_threadsafe(
            choreo.run_agent_worker(
                _store._redis, handle_api_request,
                consumer_name=f"{socket.gethostname()}:{os.getpid()}:{i}",
            ),
            _loop,
        )
    # Exactly one, deliberately -- not API_WORKER_COUNT of them. The auditor
    # read-modify-writes one JSON document per request_id, which is lock-free
    # only while a single consumer owns it; a second task would race two events
    # for the same call. Its work is a pair of JSON ops and an embedding, so one
    # keeps up with all four workers (see auditor.py's module docstring).
    asyncio.run_coroutine_threadsafe(
        auditor.run_auditor(_store._redis, _vectorizer),
        _loop,
    )

    print(f"\nOpen http://localhost:{args.web_port}/\n")
    httpd = make_server("0.0.0.0", args.web_port, app,
                        server_class=_ThreadingWSGIServer,
                        handler_class=WSGIRequestHandler)
    httpd.serve_forever()
