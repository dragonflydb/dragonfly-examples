# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""
LangGraph agent with two-tier memory (session + long-term) backed by DragonflyDB.

Short-term memory  — AsyncRedisSaver checkpointer, TTL-bounded per session thread
Long-term memory   — DragonflyRedisStore with semantic search; populated by LLM extraction
Extraction runs    — synchronously on exit + background asyncio task every 3rd response

Usage:
    python agent.py [-H host] [-p port] [-s password] [-u username]
                    [--threshold float] [--session <uuid>]
                    [--ttl <seconds>] [--no-background]
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import uuid
from collections import defaultdict
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Optional, Sequence

import numpy as np
import sqlglot
from sqlglot import exp

from dragonfly_sql.schema import IndexSchema, parse_ft_info
from dragonfly_sql.translate import resolve_name as _resolve_name

from langchain_core.embeddings import Embeddings
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools
from langchain_core.runnables import RunnableConfig
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.redis.aio import AsyncRedisSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.store.base import BaseStore, PutOp
from langgraph.store.redis.aio import (
    AsyncRedisStore,
    AsyncSearchIndex,
    Query,
    REDIS_KEY_SEPARATOR,
    RedisDocument,
    ULID,
    _decode_ns,
    _ensure_string_or_literal,
    _namespace_to_text,
    _row_to_search_item,
    _token_escaper,
    get_text_at_path,
    tokenize_path,
)
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialBackoff
from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError
from redisvl.utils.vectorize import HFTextVectorizer
from redisvl.query.filter import Tag
from redisvl.exceptions import RedisSearchError
from redisvl.schema import IndexSchema as SearchIndexSchema
from typing_extensions import TypedDict

from semanticcache import DragonflySemanticCache
from hybrid import Linear, hybrid_search, keep as hybrid_keep, RRF
from settings import (
    ACCOUNT_KEY_PREFIX,
    build_llm_kwargs,
    CACHE_DISTANCE_THRESHOLD,
    CACHE_INDEX_NAME,
    CATCHALL_CACHE_SESSION_TTL,
    DATA_LIBRARIAN_USERNAME,
    CATCHALL_CACHE_ALL_TTL,
    CHECKPOINT_PREFIX,
    CHECKPOINT_WRITE_PREFIX,
    CARDINALITY_OVERRIDE_KEY_PREFIX,
    CARDINALITY_OVERRIDE_TTL_SECONDS,
    DECISION_KEY_PREFIX,
    DEDUP_THRESHOLD,
    DFLY_TOOL_MAX_ROUNDS,
    DRAGONFLY_SSL_CA_CERT,
    DRAGONFLY_SSL_CERT_REQS,
    EMBEDDING_DIMS,
    EMBEDDING_MODEL,
    EXTRACTION_CHUNK_BUDGET,
    EXTRACTION_EVERY_N,
    KNOWLEDGE_FACT_LIMIT,
    KNOWLEDGE_MIN_SCORE,
    LLM_TEMPERATURE_CHAT,
    LLM_TEMPERATURE_EXTRACTION,
    LLM_TEMPERATURE_TOOLS,
    PROMPT_AI_TOKEN_LIMIT,
    TOOL_RESULT_PROMPT_MAX_ROWS,
    PROMPT_HUMAN_CHAR_LIMIT,
    REDIS_HEALTH_CHECK_INTERVAL,
    REDIS_POOL_MAX_CONNECTIONS,
    REDIS_PROTOCOL,
    REDIS_RETRY_BACKOFF_BASE,
    REDIS_RETRY_BACKOFF_CAP,
    REDIS_RETRY_COUNT,
    REDIS_SOCKET_CONNECT_TIMEOUT,
    REDIS_SOCKET_TIMEOUT,
    SESSION_TTL_SECONDS,
    STORE_PREFIX,
    STORE_VECTOR_PREFIX,
    TOOL_CALL_DUPLICATE_LIMIT,
    TOOL_CALL_FAILURE_RETRY_LIMIT,
    TOOL_CALL_MALFORMED_RETRY_LIMIT,
    TOOL_CALL_FORCED_RETRY_LIMIT,
    TOOL_CALL_RESCUE_BONUS_ROUNDS,
    TOOL_CALL_RESCUE_THRESHOLD,
    TOOL_CALL_STDOUT_LOG,
    DATASET_TAG_KEYWORD_MAX_VALUES,
    DATASET_TOPIC_SIMILARITY_THRESHOLD,
    TOOL_MODE_HISTORY_MESSAGES,
    TOOL_MODE_NUDGE_SIMILARITY_THRESHOLD,
    INDEX_NAMESPACE,
    TOOL_LOG_CONFIDENT_COUNT,
    TOOL_LOG_RESULT_MAX_CHARS,
    TOOL_LOG_DISTANCE_THRESHOLD,
    TOOL_LOG_HINT_LIMIT,
    TOOL_LOG_INDEX_NAME,
    TOOL_LOG_KEY_PREFIX,
    TOOL_LOG_TTL_SECONDS,
    TOPK_DAY_TTL,
    TOPK_DECAY,
    TOPK_DEPTH,
    TOPK_K,
    TOPK_MAX_INCRBY,
    TOPK_MONTH_TTL,
    TOPK_SESSION_KEY,
    TOPK_USER_KEY,
    TOPK_WIDTH,
    TOPK_YEAR_TTL,
    build_redis_url,
    parse_dragonfly_uri,
)

_initialized_topk_keys: set[str] = set()
EMPTY_RESPONSE_PLACEHOLDER = (
    "It appears I either have nothing to say, or require more tokens to complete my processing of that request"
)

# Some local model servers (e.g. mlx_lm.server, for models without registered
# tool-calling stop sequences) don't stop generation at the model's own
# end-of-turn token, leaking it — and any rambling generated past it — into
# the returned content. Truncate defensively before using any LLM response.
_SPECIAL_TOKEN_RE = re.compile(r"<\|[\w\-]+\|>")


def _truncate_at_special_token(text: str) -> str:
    match = _SPECIAL_TOKEN_RE.search(text)
    return text[:match.start()].rstrip() if match else text


# Reasoning models (e.g. DeepSeek-R1) wrap their chain-of-thought in a
# <think>...</think> block ahead of the actual answer. That reasoning is
# useful for later analysis but shouldn't be cached as the answer or shown
# in the chat UI, so callers split it out before using the response.
_THINK_BLOCK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL)


def _split_think_block(text: str) -> tuple[Optional[str], str]:
    """Split a leading/embedded <think> block out of an LLM response.

    Returns (reasoning, visible_text). reasoning is None if no block is
    present, and visible_text is the input with the block (and its tags)
    removed.
    """
    match = _THINK_BLOCK_RE.search(text)
    if not match:
        return None, text
    reasoning = match.group(1).strip()
    visible = (text[:match.start()] + text[match.end():]).strip()
    return reasoning, visible


# ── Account store: HTTP Basic Auth password + role ("user"/"librarian") ───────
# One Redis hash per chat user_id at f"{ACCOUNT_KEY_PREFIX}{user_id}". Gates
# login (app.py's _require_login) and which MCP tools a chat user can reach
# (filter_tools_for_role below). Passwords are never stored in the clear --
# PBKDF2-HMAC-SHA256 with a random per-account salt, stdlib only (no new
# dependency for something this app doesn't need bcrypt/passlib strength for).
_PASSWORD_HASH_ITERATIONS = 200_000


def _hash_password(password: str, salt: Optional[bytes] = None) -> tuple[str, str]:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PASSWORD_HASH_ITERATIONS)
    return digest.hex(), salt.hex()


def _verify_password(password: str, salt_hex: str, hash_hex: str) -> bool:
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), _PASSWORD_HASH_ITERATIONS)
    return hmac.compare_digest(digest.hex(), hash_hex)


def _decode_str(v) -> str:
    return v.decode() if isinstance(v, bytes) else v


async def get_account(redis_client, user_id: str) -> Optional[dict]:
    data = await redis_client.hgetall(f"{ACCOUNT_KEY_PREFIX}{user_id}")
    if not data:
        return None
    return {_decode_str(k): _decode_str(v) for k, v in data.items()}


async def create_account_if_missing(redis_client, user_id: str, password: str, role: str = "user") -> None:
    key = f"{ACCOUNT_KEY_PREFIX}{user_id}"
    if await redis_client.exists(key):
        return
    password_hash, salt = _hash_password(password)
    await redis_client.hset(key, mapping={"role": role, "password_hash": password_hash, "salt": salt})


async def verify_login(redis_client, user_id: str, password: str) -> Optional[str]:
    """Return the account's role if user_id/password match, else None."""
    account = await get_account(redis_client, user_id)
    if not account or not _verify_password(password, account["salt"], account["password_hash"]):
        return None
    return account["role"]


async def set_password(redis_client, user_id: str, current_password: str, new_password: str) -> bool:
    if await verify_login(redis_client, user_id, current_password) is None:
        return False
    password_hash, salt = _hash_password(new_password)
    await redis_client.hset(f"{ACCOUNT_KEY_PREFIX}{user_id}", mapping={"password_hash": password_hash, "salt": salt})
    return True


async def get_user_role(redis_client, user_id: str) -> str:
    """Defaults to the restricted "user" role if the account row is missing
    (fail-safe: no account should never mean full tool access)."""
    account = await get_account(redis_client, user_id)
    return account["role"] if account else "user"


# ── API keys: at most one per account, for programmatic callers ───────────────
# Two more fields on the same account hash (api_key_hash/api_key_created), so a
# key inherits the account's role for free. Hashed with a single SHA-256 rather
# than _hash_password: PBKDF2's 200k iterations exist to blunt guessing attacks
# on low-entropy human input, and buy nothing against a 256-bit random token
# that can't be brute-forced at any hash speed.
def _hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


async def generate_api_key(redis_client, user_id: str) -> str:
    """Mint a new API key for user_id, overwriting any existing one -- an
    account has at most one live key. Returns the raw key; only its SHA-256
    hash is ever stored, so this is the only time the caller can see it."""
    raw_key = secrets.token_urlsafe(32)
    await redis_client.hset(f"{ACCOUNT_KEY_PREFIX}{user_id}", mapping={
        "api_key_hash": _hash_api_key(raw_key),
        "api_key_created": str(int(time.time())),
    })
    return raw_key


async def revoke_api_key(redis_client, user_id: str) -> None:
    """Remove user_id's API key entirely. Not an error if none exists."""
    await redis_client.hdel(f"{ACCOUNT_KEY_PREFIX}{user_id}", "api_key_hash", "api_key_created")


async def verify_api_key(redis_client, user_id: str, raw_key: str) -> Optional[str]:
    """Return the account's role if raw_key matches user_id's stored key hash,
    else None -- same return shape as verify_login, so an auth gate can treat
    the two credential types identically once verified."""
    account = await get_account(redis_client, user_id)
    if not account or not account.get("api_key_hash"):
        return None
    if not hmac.compare_digest(_hash_api_key(raw_key), account["api_key_hash"]):
        return None
    return account["role"]


# Tools in this set are never part of a role's normal tool list, no matter
# the role -- they are not a privilege level, they are a tool no model and no
# direct-call path (the Tools Form, the SQL wizard, the librarian sample-query
# preview/confirm routes) may reach. Only /confirm_command, after re-checking
# the caller's role itself, passes include_confirm_only=True to get one.
CONFIRM_ONLY_TOOLS = frozenset({"sql_write"})


def filter_tools_for_role(tools, role: str, *, include_confirm_only: bool = False):
    """Non-librarian accounts only ever get the sql_query tool bound/listed/
    callable -- see the plan for every call site this feeds."""
    allowed = tools if role == "librarian" else [t for t in tools if t.name == "sql_query"]
    if include_confirm_only:
        return allowed
    return [t for t in allowed if t.name not in CONFIRM_ONLY_TOOLS]


_CATCHALL_PATTERNS = (
    "what do you know about me",
    "what have i told you",
    "remind me what information we have exchanged",
    "what did we talk about",
    "summarize what you know",
    "what do you remember",
    "tell me everything you know",
    "what have we discussed",
)

# ── DragonflyDB MCP tool use ──────────────────────────────────────────────────
# Only activated when the user's message contains this trigger string.

DFLY_TOOL_TRIGGER = "#DFLY-TOOL-ON"  # canonical form shown to users
_DFLY_TOOL_TRIGGER_RE = re.compile(r"#DFLY[-_]?TOOL[-_]?ON")  # also accepts #DFLY_TOOL_ON / #DFLYTOOLON
# Assisted mode: the caller converses and the agent decides, turn by turn,
# whether to look the answer up with the tools (see app.py's chat node).
DFLY_ASSISTED_TRIGGER = "#DFLY-ASSISTED"
_DFLY_ASSISTED_TRIGGER_RE = re.compile(r"#DFLY[-_]?ASSISTED")
# Tool Nudge: with Assisted mode, look this turn up even when the routing
# check says it isn't a data question (the browser's "Look it up" button).
_DFLY_LOOKUP_TRIGGER_RE = re.compile(r"#DFLY[-_]?LOOKUP")
_HELP_RE = re.compile(
    r"""^(
        # 1. Direct Help & Shortcuts
        -h
        | help (\s+ me)? [\!\?]*                                
        | (I \s+ want)? \s+ you (\s+ to)? \s+ (help | do) \s+ (it | me)
        | just \s+ help \s+ me [\!\?]*                          # 'just help me', 'just help me!'
        | show \s+ me \s+ (the | my) \s+ (info | data | information | details) [\!\?]*
        | manage (\s+ my | the)? \s+ business [\!\?]*  
        | (look \s+ at)? (\s+ my |\s+ the)? \s+ data [\!\?]*  
        | find (\s+ my |\s+ the)? \s+ (data | info | information | details)                               

        # 2. Getting Started & Lost Users
        | (where \s+ do \s+ i | how \s+ do \s+ i) \s+ (start | begin) \??
        | what \s+ am \s+ i \s+ supposed \s+ to \s+ do \??
        | (i \s+ am | im) \s+ (stuck | confused) [\!\?]*
        | (is \s+ there \s+ a | show \s+ me \s+ the) \s+ (guide | manual | docs | documentation) \??

        # 3. Discovery & Capabilities
        | how \s+ (can | do) \s+ i \s+ (see | view) \s+ my \s+ data \??
        | how \s+ do \s+ i \s+ use \s+ you \??
        | what \s+ (can | do) \s+ you \s+ do (\s+ for \s+ me)? \??
        | what \s+ are \s+ (your \s+ capabilities | you \s+ capable \s+ of) \??
        | (show | list | view) \s+ (my \s+ | the \s+)? (commands | features | options | examples) \??
        | (what | give \s+ me) \s+ (are \s+ some \s+)? examples \??

        # 4. System Behavior & Operations
        | how \s+ (does \s+ this | do \s+ you) \s+ work \??
        | what \s+ (data | indexes | settings) \s+ (do \s+ you \s+ have | are \s+ loaded) \??
        | (start \s+ over | reset | clear | wipe) [\!\?]*

        # 5. Frustration, Skepticism & Fallbacks
        | i \s+ thought \s+ you \s+ could \s+ do \s+ (stuff | that) [\!\?]*   # 'I thought you could do stuff/that'
        | (why \s+)? (cant | can't | cannot) \s+ you \s+ do \s+ (this | that | it) \??  # 'why can't you do that?', "can't you do this?"
        | (that's | thats | this \s+ is) \s+ (crap | BS | garbage | rubbish | not right) [\!\?]*  # "that's crap"
        | cmon | c'mon | come \s+ on [\!\?]*                                 # 'cmon', 'c'mon', 'come on'
        | nope [\!\?]*                                                       # 'nope'
        | wtf [\!\?]*                                                        # 'wtf'
        | you  \s+ suck [\!\?]*                                                        
        | f \s+ you [\!\?]*
        | I \s+ (want | need) \s+ my \s+ (data | info | information) [\!\?]*
        | I \s+ (want | need) \s+ to \s+ (see | get) \s+ (my | the) \s+ (data | info | information) [\!\?]*

        # 6. Rollback / Undo (optionally with a step count, e.g. "go back 2 steps")
        | (go \s+ back | roll \s* back | undo | back \s+ up)
          (\s+ (the \s+ last \s+)? \d+ \s* (steps? | turns? | messages?)?)? [\!\?]*
    )$""",
    flags=re.IGNORECASE | re.VERBOSE,
)

# Sub-matches within an already-_HELP_RE-matched prompt, used to route to one of the
# three GraphControlSkills-backed behaviors in _run_tool_chat: wipe context clean,
# roll back N turns, or fall through to an explicit forced tool call.
_RESET_RE = re.compile(r"\b(?:start\s+over|reset|clear|wipe)\b", re.IGNORECASE)
_ROLLBACK_RE = re.compile(
    r"\b(?:go\s+back|roll\s*back|undo|back\s+up)\b"
    r"(?:\s+(?:the\s+last\s+)?(?P<steps>\d+)\s*(?:steps?|turns?|messages?)?)?",
    re.IGNORECASE,
)

# ── Tool-mode nudge detection (plain chat only, tool mode OFF) ───────────────
# Deliberately broader than _HELP_RE, and deliberately a SEPARATE regex from it:
# _HELP_RE also drives the reset/rollback/forced-tool dispatch inside tool mode
# (_run_tool_chat), where a loose match on a bare word like "data" would wrongly
# hijack a real data question ("give me statistics on revenue by item") away from
# actually calling a tool. This regex is only for deciding whether a *plain* chat
# turn (no tools bound, so the LLM would otherwise just hallucinate an answer)
# should instead nudge the user toward Tool Mode + 'help'. Never use this for the
# tool-mode dispatch — use _HELP_RE for that.

_FILLER_RE = re.compile(
    r"""\b(
        ok(ay)? | please | well | hey | look | listen | so | just |
        really | actually | honestly | kind\s+of | sort\s+of | you\s+know |
        i\s+(thought|guess|suppose)\s*(that)? | i\s+mean | um+ | uh+ | like
    )\b""",
    re.IGNORECASE | re.VERBOSE,
)


def _strip_filler_words(text: str) -> str:
    """Drop common conversational padding (ok, please, 'I thought that', ...) so
    trigger-phrase matching below isn't thrown off by it."""
    stripped = _FILLER_RE.sub(" ", text)
    stripped = re.sub(r"[,.]+", " ", stripped)
    return re.sub(r"\s+", " ", stripped).strip()


_TOOL_MODE_NUDGE_RE = re.compile(
    r"""
        # data/analytics vocabulary -- with tool mode off there's no real data behind
        # the answer, so catch this anywhere in the message, not just as the whole thing
        \b(data|statistics|statistically|stats)\b

        # quantity/count questions ("how many cars", "how much revenue") -- these
        # imply real backing data just as much as the word "data" itself does, and
        # are a far more common phrasing for it in practice
        | \bhow\s+(many|much)\b

        # frustration / skepticism -- same phrases as _HELP_RE's category 5, but
        # searched anywhere in the message rather than requiring an exact whole match
        | i\s+thought\s+you\s+could\s+do\s+(stuff|that)
        | (why\s+)?(cant|can't|cannot)\s+you\s+do\s+(this|that|it)
        | (that's|thats|this\s+is)\s+(crap|bs|garbage|rubbish|not\s+right)
        | \bcmon\b | c'mon | come\s+on
        | \bnope\b | \bwtf\b | you\s+suck | f\s+you
        | i\s+(want|need)\s+(my|to\s+(see|get)\s+(my|the))\s+(data|info|information)
    """,
    re.IGNORECASE | re.VERBOSE,
)


def is_tool_mode_nudge(text: str) -> bool:
    """True if a plain-chat (tool mode off) message asks about data/statistics or
    expresses frustration, tolerant of filler words ("ok", "please", "I thought
    that", ...) around the trigger. Signals app.py's chat() to point the user at
    Tool Mode + 'help' instead of letting the LLM answer without real data.
    """
    return bool(_TOOL_MODE_NUDGE_RE.search(_strip_filler_words(text)))


# ── Semantic fallback for is_tool_mode_nudge() ───────────────────────────────
# New trigger phrasings only ever get added reactively, one production log at a
# time ("can't you do this?" vs. the "why can't you do that?" pattern that was
# already there). This is a second, lower-priority check -- only run when the
# regex above already missed -- that catches phrasings semantically close to a
# small set of known-good exemplars without needing a new regex alternative for
# every new way of asking. Deliberately conservative: a missed nudge just means
# status quo (the plain LLM answers as before), but a false positive interrupts
# innocuous chat, so the threshold favors precision over recall.

_TOOL_MODE_NUDGE_EXEMPLARS = [
    "how many things do I have available",
    "what's my revenue by item this month",
    "give me the numbers on my business",
    "show me my data",
    "what does my data look like",
    "why can't you just do this for me",
    "come on, I know you can actually do this",
    "this isn't working, can you actually help me",
    "I need to see my information",
    "just tell me what's in my system",
]

_tool_mode_nudge_exemplar_vecs: Optional[np.ndarray] = None


def _tool_mode_nudge_similarity(vectorizer: HFTextVectorizer, text: str) -> float:
    """Cosine similarity between `text` and the closest exemplar phrase above.
    Synchronous/CPU-bound (runs the embedding model) -- call via run_in_executor
    from async code, never directly on the event loop."""
    global _tool_mode_nudge_exemplar_vecs
    if _tool_mode_nudge_exemplar_vecs is None:
        _tool_mode_nudge_exemplar_vecs = np.array(
            [vectorizer.embed(p) for p in _TOOL_MODE_NUDGE_EXEMPLARS], dtype=np.float32
        )
    vec = np.array(vectorizer.embed(text), dtype=np.float32)
    norms = np.linalg.norm(_tool_mode_nudge_exemplar_vecs, axis=1) * np.linalg.norm(vec)
    similarities = (_tool_mode_nudge_exemplar_vecs @ vec) / np.clip(norms, 1e-9, None)
    return float(similarities.max())


async def is_tool_mode_nudge_semantic(vectorizer: HFTextVectorizer, text: str) -> bool:
    """Fallback for is_tool_mode_nudge() -- only meant to be checked when that
    regex already returned False. Embeds `text` and compares it against
    _TOOL_MODE_NUDGE_EXEMPLARS by cosine similarity."""
    loop = asyncio.get_running_loop()
    similarity = await loop.run_in_executor(None, _tool_mode_nudge_similarity, vectorizer, text)
    return similarity >= TOOL_MODE_NUDGE_SIMILARITY_THRESHOLD


# ── Dataset routing (session-level semantic scoping) ─────────────────────────
# Once a session has a fixed set of selected datasets (app.py's dataset-picker
# modal), messages that don't semantically match any of them are refused
# before an LLM is ever called. Each dataset's "topic" is a short text blob
# built from its index/field names plus an optional human-written description
# -- see DATASET_DESCRIPTIONS_NS below, edited via app.py's data-librarian
# page -- embedded once and cached, same pattern as _tool_mode_nudge_similarity
# above but with one embedding per dataset instead of one fixed exemplar set.

DATASET_DESCRIPTIONS_NS: tuple[str, ...] = ("dataset_descriptions",)


def _dataset_topic_text(dataset: dict, description: Optional[str]) -> str:
    name = dataset.get("name", "")
    words = re.sub(r"^idx_?", "", name, flags=re.IGNORECASE)
    words = re.sub(r"[_:]+", " ", words).strip()
    field_names = [f["name"] for f in dataset.get("fields", []) if isinstance(f, dict) and f.get("name")]
    parts = [words or name]
    if description:
        parts.append(description)
    if field_names:
        parts.append("fields: " + ", ".join(field_names))
    return ". ".join(parts)


_dataset_topic_vecs: dict[str, np.ndarray] = {}


def invalidate_dataset_topic_embedding(name: str) -> None:
    """Drop a dataset's cached topic embedding so the next on-topic check
    re-embeds it with fresh text -- call after its description changes."""
    _dataset_topic_vecs.pop(name, None)


# ── Dataset routing: exact TAG-value keyword match ───────────────────────────
# Cosine similarity against a dataset's name/description/field-name blob
# misses questions phrased around a *value* rather than a field ("how many
# items are blue" -- "blue" never appears in that blob, only "COLOR" does).
# This pulls each dataset's own low-cardinality TAG field values (via
# FT.TAGVALS) as literal keywords and checks those with an exact word match,
# ORed with the existing embedding check -- catching the exact-term case the
# embedding can miss without diluting the topic vector with raw values.
_dataset_tag_keywords: dict[str, frozenset[str]] = {}


async def _fetch_dataset_tag_keywords(store: BaseStore, dataset: dict) -> frozenset[str]:
    name = dataset.get("name", "")
    cached = _dataset_tag_keywords.get(name)
    if cached is not None:
        return cached

    keywords: set[str] = set()
    tag_fields = [
        f.get("name") for f in dataset.get("fields", [])
        if isinstance(f, dict) and f.get("type") == "TAG" and f.get("name")
    ]
    for field in tag_fields:
        try:
            values = await store._redis.execute_command("FT.TAGVALS", name, field)
        except Exception:
            continue
        # A TAG field this cardinal is an identifier (VEHICLE_ID, RIDER_ID, ...),
        # not a category -- its values are noise for topic routing, not signal.
        if not values or len(values) > DATASET_TAG_KEYWORD_MAX_VALUES:
            continue
        keywords.update(v.decode().lower() if isinstance(v, bytes) else str(v).lower() for v in values)

    result = frozenset(keywords)
    _dataset_tag_keywords[name] = result
    return result


async def get_dataset_tag_keywords(store: BaseStore, datasets: list[dict]) -> dict[str, frozenset[str]]:
    """{dataset_name: {lowercased TAG values}} for every dataset in `datasets`,
    restricted to fields under DATASET_TAG_KEYWORD_MAX_VALUES distinct values."""
    return {
        ds["name"]: await _fetch_dataset_tag_keywords(store, ds)
        for ds in datasets if ds.get("name")
    }


def _message_matches_tag_keywords(text: str, datasets: list[dict], tag_keywords: dict[str, frozenset[str]]) -> bool:
    text_lower = text.lower()
    for ds in datasets:
        for keyword in tag_keywords.get(ds.get("name", ""), ()):
            if re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", text_lower):
                return True
    return False


def _dataset_topic_vec(vectorizer: HFTextVectorizer, dataset: dict, description: Optional[str]) -> np.ndarray:
    name = dataset.get("name", "")
    vec = _dataset_topic_vecs.get(name)
    if vec is None:
        vec = np.array(vectorizer.embed(_dataset_topic_text(dataset, description)), dtype=np.float32)
        _dataset_topic_vecs[name] = vec
    return vec


def _message_topic_similarity(
    vectorizer: HFTextVectorizer, text: str, datasets: list[dict], descriptions: dict[str, str],
) -> float:
    """Cosine similarity between `text` and the closest dataset's topic vector.
    Synchronous/CPU-bound -- call via run_in_executor from async code."""
    topic_vecs = np.array(
        [_dataset_topic_vec(vectorizer, ds, descriptions.get(ds.get("name", ""))) for ds in datasets]
    )
    msg_vec = np.array(vectorizer.embed(text), dtype=np.float32)
    norms = np.linalg.norm(topic_vecs, axis=1) * np.linalg.norm(msg_vec)
    similarities = (topic_vecs @ msg_vec) / np.clip(norms, 1e-9, None)
    return float(similarities.max())


async def is_message_on_topic(
    vectorizer: HFTextVectorizer,
    text: str,
    datasets: list[dict],
    descriptions: dict[str, str],
    tag_keywords: dict[str, frozenset[str]] | None = None,
) -> tuple[bool, float]:
    """True (plus the raw similarity score, for activity-log detail) if `text`
    is close enough to at least one of `datasets`' topics. An empty/unset
    `datasets` list means routing hasn't been set up for the session yet --
    treat as unrestricted rather than refusing everything.

    Checks an exact TAG-value keyword hit first (see
    _message_matches_tag_keywords) -- a message naming a real data value
    ("blue") rather than a field name ("COLOR") can score below the cosine
    threshold even though it's squarely on-topic."""
    if not datasets:
        return True, 1.0
    if tag_keywords and _message_matches_tag_keywords(text, datasets, tag_keywords):
        return True, 1.0
    loop = asyncio.get_running_loop()
    score = await loop.run_in_executor(
        None, _message_topic_similarity, vectorizer, text, datasets, descriptions
    )
    return score >= DATASET_TOPIC_SIMILARITY_THRESHOLD, score


# ── Dataset scoping: validate an explicitly user-named table/index ──────────
# is_message_on_topic (above) filters free-form questions by semantic
# similarity before the LLM ever runs. That's the wrong tool for the handful
# of places where the user (not the model) names a table/index outright --
# the SQL wizard's table/column picker, VERBATIM_MODE's typed tool_name(args)
# calls, and the Tools Form's manual tool invocations. There, the ask is
# simpler and should be exact: is this literal name one of the session's
# selected datasets? Used at each of those call sites to reject with a plain
# "unavailable" message rather than run a query against out-of-scope data.

_DESCRIBE_TABLE_RE = re.compile(r"^\s*DESCRIBE\s+([A-Za-z0-9_:]+)", re.IGNORECASE)


def _sql_target_table(sql: str) -> Optional[str]:
    """Best-effort extraction of the single table/index a SQL statement
    targets. Returns None for statements with no single named target (e.g.
    "SHOW TABLES", or text that doesn't parse) -- callers treat that as
    nothing to validate, not as a match.
    """
    describe_match = _DESCRIBE_TABLE_RE.match(sql)
    if describe_match:
        return describe_match.group(1)
    try:
        table, _columns = _shape_references(sql)
        return table
    except Exception:
        return None


def resolve_query_target(tool_name: str, args: Optional[dict]) -> Optional[str]:
    """The table/index name a tool call reads from, if it names exactly one.
    Every dfly-mcp data tool but sql_query takes an `index` argument directly;
    sql_query embeds it in the SQL text instead. Returns None when the call
    doesn't target a single named table/index (e.g. "SHOW TABLES", or a tool
    with no index-shaped argument) -- treat that as nothing to validate.
    """
    args = args or {}
    if isinstance(args.get("index"), str):
        return args["index"]
    if tool_name == "sql_query" and isinstance(args.get("sql"), str):
        return _sql_target_table(args["sql"])
    return None


def dataset_unavailable_message(target: str, dataset_names: list[str]) -> str:
    available = ", ".join(dataset_names) if dataset_names else "(none selected)"
    return (
        f"'{target}' isn't one of this session's selected datasets — that data "
        f"is unavailable in this session. Available: {available}."
    )


def check_dataset_scope(
    tool_name: str, args: Optional[dict], dataset_names: Optional[list[str]]
) -> Optional[str]:
    """None if the call is in scope (or there's nothing to check), else the
    rejection message to show the user instead of running it. `dataset_names`
    absent/empty means no session-bound selection exists yet -- same
    unrestricted convention as is_message_on_topic.
    """
    if not dataset_names:
        return None
    target = resolve_query_target(tool_name, args)
    if target and target not in dataset_names:
        return dataset_unavailable_message(target, dataset_names)
    return None


# Redis verbs redis_command may run without a separate human confirmation --
# default-deny, so a write, a destructive command, or anything this list
# doesn't recognize always needs a human to hit the confirm_command endpoint
# themselves, never the model's own say-so. Checked here, before the tool is
# ever called, rather than inside it (mcp/src/dfly_mcp/tools/raw.py's
# _BLOCKED_COMMANDS): FastMCP masks a tool-raised exception into a
# plain-text result instead of an error status (see _MCP_MASKED_ERROR_RE),
# so a check inside the tool couldn't reliably stop the round loop from
# treating a blocked write as just another retryable failure.
_REDIS_READ_ONLY_VERBS = {
    "GET", "MGET", "EXISTS", "TYPE", "TTL", "PTTL", "STRLEN",
    "HGET", "HMGET", "HGETALL", "HKEYS", "HVALS", "HLEN", "HEXISTS",
    "LRANGE", "LLEN", "LINDEX",
    "SMEMBERS", "SISMEMBER", "SCARD",
    "ZRANGE", "ZRANGEBYSCORE", "ZSCORE", "ZCARD", "ZRANK",
    "SCAN", "HSCAN", "SSCAN", "ZSCAN", "KEYS", "DBSIZE",
    "JSON.GET", "JSON.MGET", "JSON.TYPE",
    "FT.SEARCH", "FT.AGGREGATE", "FT.INFO", "FT._LIST", "FT.TAGVALS",
    "XLEN", "XRANGE",
    "PFCOUNT",
}


def redis_command_confirmation_message(args: Optional[dict]) -> Optional[str]:
    """None if a redis_command call is a known read-only verb and may run
    immediately, else the message to show the user instead of executing it.
    A human confirms by calling POST .../confirm_command with this exact
    command and args -- a route the chat model has no way to reach itself,
    so this is a real gate on the model's own choices, not a flag it could
    set on its own call.
    """
    args = args or {}
    command = str(args.get("command", "")).strip()
    if command.upper() in _REDIS_READ_ONLY_VERBS:
        return None
    call_args = args.get("args")
    # call_args may be a list, a single bare string, or absent -- redis_command's
    # own signature accepts all three (see mcp/src/dfly_mcp/tools/_coerce.py).
    # Iterating a bare string directly would join its characters one by one.
    arg_list = call_args if isinstance(call_args, list) else ([call_args] if call_args else [])
    shown = f"{command} {' '.join(str(a) for a in arg_list)}" if arg_list else command
    return (
        f"'{shown}' was not run. redis_command needs a human to confirm it first, outside this chat -- "
        f"POST /u/<user_id>/api/chat/<session_id>/confirm_command with "
        f'{{"command": {json.dumps(command)}, "args": {json.dumps(call_args)}}}. '
        "Tell the user this exact command needs their confirmation and stop -- don't retry it or work around it."
    )


_SQL_WRITE_VERBS = {exp.Insert: "INSERT", exp.Update: "UPDATE"}


def sql_query_confirmation_message(args: Optional[dict], role: str) -> Optional[str]:
    """None if a sql_query call is a read (or text sql_query will reject on
    its own merits) and may run immediately, else the message to show instead
    of executing it. Mirrors redis_command_confirmation_message in shape and
    in why it runs here, before the tool, rather than inside it: FastMCP
    masks a tool-raised exception as ordinary text, so a refusal inside
    sql_query would read to the round loop as a retryable flake, not a
    stop-and-ask signal.

    Classification is cheap and allowlist-shaped (sqlglot's top-level node
    type only, no schema fetch, no FT translation) -- same cost profile as
    redis_command's verb-string check, so it's safe to run unconditionally.

    Write access is librarian-only, mirroring redis_command's own role
    restriction: a non-librarian account gets a flat refusal, never
    confirmation instructions it has no way to act on (confirm_command
    enforces the same role check server-side, independent of this message --
    this is UX, not the security boundary)."""
    sql = str((args or {}).get("sql", "")).strip()
    if not sql:
        return None
    masked_sql, _ = _mask_colon_table(sql)
    try:
        parsed = sqlglot.parse_one(masked_sql)
    except Exception:
        return None  # a real parse error surfaces from sql_query itself, not here
    verb = _SQL_WRITE_VERBS.get(type(parsed))
    if verb is None:
        return None
    if role != "librarian":
        return f"{verb} via sql_query requires a librarian account; this request was not run."
    return (
        f"This {verb} was not run. sql_query writes need a human to confirm them first, outside this "
        f'chat -- POST /u/<user_id>/api/chat/<session_id>/confirm_command with {{"tool": "sql_query", '
        f'"args": {json.dumps(args)}}}. '
        "Tell the user this exact query needs their confirmation and stop -- don't retry it or work around it."
    )


# ── Data librarian: human-curated dataset descriptions ───────────────────────
# One optional short description per dataset, blended into its topic text
# above for more accurate routing. Persisted in the shared store under
# DATASET_DESCRIPTIONS_NS (key = index name, value = {"description": str}),
# loaded once per process and cached here; app.py's Basic-Auth-gated librarian
# routes are the only callers of set_dataset_description().

_dataset_descriptions: dict[str, str] = {}
_dataset_descriptions_loaded = False


async def get_dataset_descriptions(store: BaseStore) -> dict[str, str]:
    global _dataset_descriptions_loaded
    if not _dataset_descriptions_loaded:
        try:
            items = await store.asearch(DATASET_DESCRIPTIONS_NS, limit=1000)
            for item in items:
                _dataset_descriptions[item.key] = item.value.get("description", "")
        except Exception:
            pass
        _dataset_descriptions_loaded = True
    return _dataset_descriptions


async def set_dataset_description(store: BaseStore, name: str, description: str) -> None:
    await get_dataset_descriptions(store)  # ensure loaded before mutating
    description = description.strip()
    if description:
        _dataset_descriptions[name] = description
        await store.aput(DATASET_DESCRIPTIONS_NS, name, {"description": description}, index=False)
    else:
        _dataset_descriptions.pop(name, None)
        await store.aput(DATASET_DESCRIPTIONS_NS, name, None)
    invalidate_dataset_topic_embedding(name)


# ── System/capability meta-questions (either tool-mode state) ────────────────
# "what can you do?", "how does this work?", "help function?" ask about the
# system itself, not for data or for help using it -- answer with a fixed,
# deterministic explanation instead of letting the LLM describe its own
# architecture (small local models are unreliable at that and may just
# fabricate something). Checked before the tool_mode branch in both chat()
# nodes, so it short-circuits regardless of whether Tool Mode happens to be on.

DEFAULT_TOOL_MODE_HOW_TO_ENABLE = 'start your message with "#DFLY-TOOL-ON"'


def system_capability_explanation(
    dataset_names: Optional[list[str]] = None,
    how_to_enable: str = DEFAULT_TOOL_MODE_HOW_TO_ENABLE,
) -> str:
    """Answer for "what can you do?"/"how does this work?" etc. Always names
    Tool Mode and nudges the user to turn it on, since that's the only way I
    can actually use tools and reach real data rather than just chatting --
    a bare mode description without a nudge left users who needed Tool Mode
    unaware they should turn it on.

    how_to_enable carries the enable instructions, since REPL and the web app
    use different mechanisms (typing the trigger string vs. a "Tool On"
    toggle that appends it for you) -- callers pass their own interface's
    instructions; it defaults to the REPL's.

    dataset_names extends the answer to name this session's selected
    dataset(s) when the dataset picker (app.py's chat_select_datasets) has
    already locked some in, so the nudge says what data Tool Mode actually
    reaches for this session rather than leaving it abstract.
    """
    text = (
        "I run in two modes: conversational general-purpose, and Tool Mode, "
        "where I use tools to query and act on your actual data instead of "
        "just talking about it in general terms. If your question is about "
        f"your data, turn Tool Mode on so I can look it up -- {how_to_enable}."
    )
    if dataset_names:
        text += f" For this session, that means querying data from: {', '.join(dataset_names)}."
    return text


SYSTEM_CAPABILITY_EXPLANATION = system_capability_explanation()

_SYSTEM_CAPABILITY_RE = re.compile(
    r"""
        help \s+ function \??
        | what \s+ (is|does) \s+ (the \s+)? help \s+ function (\s+ do)? \??
        | what \s+ can \s+ you \s+ do (\s+ for \s+ me)? \??
        | what \s+ are \s+ your \s+ capabilities \??
        | what \s+ (kind|type) \s+ of \s+ (assistant|agent|bot) \s+ are \s+ you \??
        # _FILLER_RE strips "kind of"/"sort of" as filler, so also match what's
        # left over when that happened as part of this exact phrase
        | what \s+ (assistant|agent|bot) \s+ are \s+ you \??
        | how \s+ does \s+ this \s+ work \??
        | how \s+ does \s+ (this|the) \s+ (system|app|application) \s+ work \??
        | what \s+ is \s+ this \s+ (system|app|application) \??
        | tell \s+ me \s+ about \s+ (yourself|this \s+ (system|app|application))
        | what \s+ modes? \s+ (do \s+ you \s+ have|are \s+ there)
    """,
    re.IGNORECASE | re.VERBOSE,
)


def is_system_capability_question(text: str) -> bool:
    """True if the message asks about the system's nature/capabilities or the
    help function itself (e.g. "what can you do?", "how does this work?", "help
    function?"), tolerant of the same filler words as is_tool_mode_nudge.
    """
    return bool(_SYSTEM_CAPABILITY_RE.search(_strip_filler_words(text)))


# ── Tool-mode deflection filter ───────────────────────────────────────────────
# In tool mode, tools ARE bound and real results ARE available -- so a response
# claiming otherwise ("I'm sorry, but as an AI language model, I don't have
# access to external systems or databases...") is always wrong, never a
# legitimate answer. _run_tool_chat checks this only on a round that produced no
# tool call, and replaces the deflection with a live tool listing instead of
# returning it to the user verbatim.

_DEFLECTION_RE = re.compile(
    r"""
        as \s+ an? \s+ ai (\s+ language \s+ model)?
        | i'?m \s+ (just \s+ )? an? \s+ ai (\s+ language \s+ model)?
        # up to 2 filler words between "have" and "access" -- e.g. "don't have
        # DIRECT access" slipped through when this required exact adjacency
        | i \s+ (don't|do\s+not|cannot|can't) \s+ have \s+ (\w+\s+){0,2} (access|the\s+ability\s+to\s+access)
        | i \s+ (cannot|can't) \s+ access
        | i \s+ don't \s+ have \s+ real[- ]time \s+ access
        # "I can't execute/run this directly, you can run it yourself/in your ..."
        # -- observed in practice as the model's most common way of describing a
        # tool call instead of making one, even when explicitly told to
        | i \s+ (can't|cannot) \s+ (execute|run) \s+ (the|this|that)? \s* (query|command|tool)? \s* directly
        | you \s+ can \s+ run \s+ (this|that) \s+ (query|command)? \s* (yourself|in \s+ your)
        # broader form of the same idea: "you would need to run a query in the
        # relevant system/tool" -- a different phrasing of "go do it yourself
        # elsewhere" not covered by the narrower pattern above
        | you \s+ (would \s+)? (need \s+ to|have \s+ to|can|could|should) \s+ (run|execute) \b .{0,80}? \b (yourself|in \s+ (your|the) \s+ \w+)
    """,
    re.IGNORECASE | re.VERBOSE | re.DOTALL,
)


_QUESTION_RE = re.compile(r"\?(?=[\s*_\"')\]]|$)")


def asks_the_user(text: str) -> bool:
    """True if any sentence in the reply is a question ("Which metric do
    you want...?"), not just the last one -- the model often asks first and
    then closes with an offer. Such a reply is never cached: replaying it to
    a similar prompt re-asks a question the new prompt may already answer.
    A "?" inside a URL isn't followed by whitespace, so it doesn't count."""
    return bool(_QUESTION_RE.search(text))


def is_deflection(text: str) -> bool:
    """True if `text` deflects with a stock "I don't have access"/"as an AI
    language model" disclaimer instead of using the tools actually available.
    """
    return bool(text) and bool(_DEFLECTION_RE.search(text))


def tool_listing_message(
    tool_map: dict,
    lead_in: str = (
        "I do have access to your data — here are the tools I can use. "
        "Just tell me which one you want (or describe what you're after) and "
        "I'll use it:"
    ),
) -> str:
    """A live listing of the tools currently bound, with an offer to run one
    directly in VERBATIM_MODE. Default lead_in is for when the model deflects
    instead of using a tool; pass a different lead_in for other callers (e.g.
    giving up honestly after repeated tool-call failures). tool_map is the
    {name: BaseTool} dict _run_tool_chat already builds from the bound MCP tools.
    """
    names = "\n".join(f"- {name}" for name in sorted(tool_map))
    return (
        f"{lead_in}\n" + names +
        "\n\nNB: send me the exact call yourself instead -- tool_name(args), e.g. "
        "sql_query(sql=\"SELECT ...\") -- and I will execute it verbatim."
    )


def _tool_call_failure_message(tool_map: dict) -> str:
    """Deterministic, no-LLM-call fallback for when tool calls kept failing even
    after corrective nudges. Never let the model compose this one -- that's
    exactly the path that previously let it fabricate a plausible-sounding wrong
    answer (e.g. reporting an unrelated total as the filtered count it was asked
    for) instead of admitting it couldn't get a real result.
    """
    return tool_listing_message(
        tool_map,
        lead_in=(
            "I wasn't able to get a reliable answer — the tool calls I tried kept "
            "failing. You can run one yourself in VERBATIM_MODE instead (type the "
            "exact call, e.g. tool_name(args), and I'll execute it directly). "
            "Available tools:"
        ),
    )


# ── Relevance sanity-check: catch a SUCCESSFUL tool call that answers a
# different question than the one asked ────────────────────────────────────
# Observed in practice: asked "how many scooters are in paris?", the model
# called ft_aggregate with query="*" and a GROUPBY on an unrelated field
# (copied near-verbatim from that tool's own docstring example), got a real
# result back, and confidently reported one of its numbers as if it were the
# Paris/scooter count -- neither "paris" nor "scooter" appeared anywhere in
# the call's args or its result. A tool call *failing* is already handled
# (see _tool_call_failure_message above); this covers the harder case where
# the call *succeeds* but never engages with what the question actually named.
#
# Deliberately a cheap heuristic, not a real relevance judge: it only checks
# whether at least one distinctive word from the question shows up anywhere
# in the call's args/result text. That's enough to catch "ignored every named
# entity in the question" (this failure mode) without adding another LLM call
# or blocking legitimate answers that just don't happen to echo the question's
# wording verbatim.

_RELEVANCE_STOPWORDS = frozenset({
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
    "how", "what", "which", "who", "whom", "whose", "when", "where", "why",
    "do", "does", "did", "done", "doing",
    "i", "you", "he", "she", "it", "we", "they", "me", "him", "her", "us", "them",
    "my", "your", "his", "its", "our", "their",
    "to", "of", "in", "on", "at", "for", "with", "by", "from", "about", "into", "out",
    "many", "much", "some", "any", "all", "no", "not", "and", "or", "but",
    "can", "could", "will", "would", "should", "shall", "may", "might", "must",
    "find", "get", "show", "tell", "give", "see", "know", "want", "need",
    "there", "here", "this", "that", "these", "those",
    "currently", "now", "today", "please", "just",
})
_RELEVANCE_WORD_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{2,}")


def _extract_distinctive_terms(text: str) -> list[str]:
    """Content words from `text` with common stopwords/question-scaffolding
    removed and a crude plural->singular normalization (trailing 's' stripped)
    so "scooters" matches a call/result that says "scooter". Order-preserving,
    de-duplicated.
    """
    seen: set[str] = set()
    terms: list[str] = []
    for word in _RELEVANCE_WORD_RE.findall(text.lower()):
        if word in _RELEVANCE_STOPWORDS:
            continue
        term = word[:-1] if word.endswith("s") and len(word) > 3 else word
        if term not in seen:
            seen.add(term)
            terms.append(term)
    return terms


def _looks_relevant(terms: list[str], *texts: str) -> bool:
    """True if at least one distinctive term appears in the joined texts (or
    there were no distinctive terms to check in the first place)."""
    if not terms:
        return True
    haystack = " ".join(t.lower() for t in texts if t)
    return any(term in haystack for term in terms)


# Words every extracted memory is phrased with ("User prefers ...", "User's
# name is ..."), so they say nothing about whether a reply used it.
_MEMORY_FRAME_WORDS = frozenset({
    "user", "prefer", "preference", "like", "name", "live", "work", "has", "have",
    "favorite", "use", "interested", "mentioned", "asked", "session", "location",
})


def uses_memories(reply: str, prompt: str, memories: list[str]) -> bool:
    """True if the reply repeats a distinctive word from one of the injected
    memories that the prompt itself didn't contain -- "what's the weather
    where I live?" answered with "In Indiana, ..." from "User lives in
    Indiana". Every turn gets the top memories injected whether relevant or
    not, so injection alone can't be the signal."""
    reply_terms = set(_extract_distinctive_terms(reply))
    prompt_terms = set(_extract_distinctive_terms(prompt))
    return any(
        (set(_extract_distinctive_terms(m)) - prompt_terms - _MEMORY_FRAME_WORDS) & reply_terms
        for m in memories
    )


def _relevance_nudge(terms: list[str]) -> str:
    return (
        f"Check before answering: the question mentions {', '.join(terms)}, but "
        "neither your last call's arguments nor its result mention any of them. "
        "If that call doesn't actually answer the question as asked, make a call "
        "that filters/groups by the specific things named in the question (e.g. "
        "numeric_aggregate with filters={...}) — don't report a number from an "
        "unrelated breakdown as if it answers this question."
    )


def _append_relevance_caveat(content: str, terms: list[str]) -> str:
    return (
        f"{content.rstrip()}\n\n(Note: my last data lookup didn't reference "
        f"{', '.join(terms)} from your question — double-check this actually "
        "answers what you asked.)"
    )


# ── VERBATIM_MODE: explicit tool_name(args) calls, executed deterministically ─
# Even with tool_choice="required" and an explicit instruction, this model can
# still narrate a tool call ("here's the query you could run...") instead of
# making one -- observed repeatedly in practice, including when the user typed
# the exact call syntax themselves. When the whole message is already an
# unambiguous "tool_name(args...)" call naming a real bound tool, there's no
# judgment left to make: parse it and execute it directly, bypassing the LLM's
# decision for that turn entirely.

_VERBATIM_CALL_RE = re.compile(r"^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\((.*)\)\s*\.?\s*$", re.DOTALL)


_BRACKET_PAIRS = {"(": ")", "[": "]", "{": "}"}


def _split_top_level_args(arg_str: str) -> list[str]:
    """Split a comma-separated argument list, respecting quoting AND
    (),[],{} nesting so a quoted value or a nested list/object containing a
    comma isn't split apart -- e.g. {"helpful_1": [6, null]} stays one token."""
    args: list[str] = []
    current: list[str] = []
    quote_char = None
    bracket_stack: list[str] = []
    for ch in arg_str:
        if quote_char:
            current.append(ch)
            if ch == quote_char:
                quote_char = None
            continue
        if ch in ("'", '"'):
            quote_char = ch
            current.append(ch)
            continue
        if ch in _BRACKET_PAIRS:
            bracket_stack.append(_BRACKET_PAIRS[ch])
            current.append(ch)
            continue
        if bracket_stack and ch == bracket_stack[-1]:
            bracket_stack.pop()
            current.append(ch)
            continue
        if ch == "," and not bracket_stack:
            args.append("".join(current).strip())
            current = []
            continue
        current.append(ch)
    if current:
        args.append("".join(current).strip())
    return [a for a in args if a != ""]


def _coerce_verbatim_value(token: str):
    """Best-effort type coercion for one positional argument token: a leading
    {/[ is parsed as JSON (object/array), quoted strings are unquoted, true/
    false/null are converted, numbers are parsed — everything else is passed
    through as a plain string."""
    if token[:1] in ("{", "["):
        try:
            return json.loads(token)
        except json.JSONDecodeError:
            pass
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        return token[1:-1]
    low = token.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "none"):
        return None
    try:
        return int(token)
    except ValueError:
        pass
    try:
        return float(token)
    except ValueError:
        pass
    return token


_KWARG_TOKEN_RE = re.compile(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*(.*)$", re.DOTALL)


def parse_verbatim_tool_call(prompt: str, tool_map: dict) -> Optional[dict]:
    """If `prompt` is itself a "tool_name(arg1, arg2, ...)" call naming a real
    bound tool, resolve it into a tool-call dict. Plain tokens map onto that
    tool's parameters positionally, in schema-declared order (e.g.
    "numeric_aggregate(idx, helpful_1, SUM, helpful_1)" -> index/numeric_field/
    stat/group_by). A token shaped like "name=value" is instead treated as a
    keyword argument for that named parameter -- e.g. "sample_data(idx,
    count=8)" -> {"index": "idx", "count": 8} -- rather than being passed
    through positionally as the literal string "count=8" (observed in
    practice: a naive "name=value" invocation used to land on the next
    positional slot whole, unparsed, and fail type validation). A "name=value"
    token only counts as a keyword arg when `name` matches a real parameter of
    this tool, so an ordinary positional string value that happens to contain
    "=" isn't misread as one. Returns None if the message isn't that shape, or
    doesn't name a real tool.
    """
    match = _VERBATIM_CALL_RE.match(prompt.strip())
    if not match:
        return None
    name, arg_str = match.group(1), match.group(2)
    tool = tool_map.get(name)
    if tool is None:
        return None
    schema = getattr(tool, "args_schema", None)
    properties = list(schema.get("properties") or {}) if isinstance(schema, dict) else []

    args: dict = {}
    next_positional = 0
    for token in _split_top_level_args(arg_str):
        kwarg_match = _KWARG_TOKEN_RE.match(token)
        if kwarg_match and kwarg_match.group(1) in properties:
            args[kwarg_match.group(1)] = _coerce_verbatim_value(kwarg_match.group(2).strip())
            continue
        while next_positional < len(properties) and properties[next_positional] in args:
            next_positional += 1
        if next_positional < len(properties):
            args[properties[next_positional]] = _coerce_verbatim_value(token)
            next_positional += 1
    return {"name": name, "args": args, "id": f"verbatim_{uuid.uuid4()}", "type": "tool_call"}


# ── Translate a tool-call example into runnable VERBATIM_MODE syntax ─────────
# The model deflects in more than one shape: sometimes a bare {"index": ...,
# "stat": ...} JSON blob, sometimes raw command-line syntax like
# "FT.SEARCH idx @field:value" in a ```sql (or any/no) fence -- neither is
# something the user can actually type (VERBATIM_MODE expects tool_name(args)).
# Translate whichever shape shows up into the real runnable form instead of
# leaving the user with an example they can't use.

_CODE_FENCE_RE = re.compile(r"```(?:[a-zA-Z]*)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)
_TOOL_NAME_MENTION_RE = re.compile(r"[`*]{1,2}([a-zA-Z_][a-zA-Z0-9_]*)[`*]{1,2}")

# Raw Redis/Dragonfly commands that have a nicer dedicated tool wrapper --
# translate to those instead of the generic redis_command escape hatch when we
# recognize the command, since the wrapper post-processes the raw reply
# (JSON "$" field decoding, VECTOR field exclusion, ...).
_RAW_COMMAND_TOOL_MAP = {
    "FT.SEARCH": "ft_search",
    "FT.AGGREGATE": "ft_aggregate",
    "FT.TAGVALS": "tag_values",
    "FT._LIST": "list_search_indexes",
}
_COMMAND_TOKEN_RE = re.compile(r"^[A-Z][A-Z0-9_.]*$")


def _tokenize_command_line(line: str) -> list[str]:
    """Split a raw command line into whitespace-separated tokens, respecting
    quoted substrings so a quoted value containing a space isn't split apart."""
    tokens: list[str] = []
    current: list[str] = []
    quote_char = None
    for ch in line:
        if quote_char:
            if ch == quote_char:
                quote_char = None
            else:
                current.append(ch)
            continue
        if ch in ("'", '"'):
            quote_char = ch
            continue
        if ch.isspace():
            if current:
                tokens.append("".join(current))
                current = []
            continue
        current.append(ch)
    if current:
        tokens.append("".join(current))
    return tokens


def _translate_raw_command_line(blob: str, tool_map: dict) -> Optional[str]:
    """If `blob` looks like a raw "COMMAND arg1 arg2 ..." invocation (e.g. the
    model showing "FT.SEARCH idx @field:value" instead of calling a tool),
    translate it into runnable VERBATIM_MODE syntax: known FT.* commands map
    onto their dedicated tool wrapper; anything else falls back to the generic
    redis_command escape-hatch tool, which can run any non-destructive command.
    """
    tokens = _tokenize_command_line(" ".join(blob.split()))
    if not tokens or not _COMMAND_TOKEN_RE.match(tokens[0]):
        return None
    command, rest = tokens[0].upper(), tokens[1:]

    tool_name = _RAW_COMMAND_TOOL_MAP.get(command)
    if tool_name == "ft_search" and len(rest) >= 2:
        return build_verbatim_call("ft_search", {"index": rest[0], "query": " ".join(rest[1:])}, tool_map)
    if tool_name == "ft_aggregate" and len(rest) >= 2:
        args = {"index": rest[0], "query": rest[1]}
        if len(rest) > 2:
            args["pipeline"] = " ".join(rest[2:])
        return build_verbatim_call("ft_aggregate", args, tool_map)
    if tool_name == "tag_values" and len(rest) >= 2:
        return build_verbatim_call("tag_values", {"index": rest[0], "field": rest[1]}, tool_map)
    if tool_name == "list_search_indexes":
        return build_verbatim_call("list_search_indexes", {"index": rest[0]} if rest else {}, tool_map)

    return build_verbatim_call("redis_command", {"command": command, "args": rest}, tool_map)


def _format_verbatim_token(value) -> str:
    """Render one argument value back into VERBATIM_MODE call syntax."""
    if isinstance(value, str):
        return value
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    return json.dumps(value)


# Parameter names that only make sense on a "compute/aggregate" tool -- when a
# JSON blob has none of these and ties between candidates, the plain-retrieval
# tool is the far more likely intent (e.g. ft_search vs ft_aggregate: both
# require just {index, query}, but ft_aggregate without a pipeline computes
# nothing -- it's essentially never what a bare index+query call means).
_COMPUTE_FLAVORED_PARAMS = frozenset({"pipeline", "stat", "group_by", "numeric_field", "reducer"})


def _resolve_tool_for_args(text: str, args: dict, tool_map: dict) -> Optional[str]:
    """Find which bound tool a bare {arg: value, ...} JSON blob is for: prefer
    an explicit mention of a real tool name in the surrounding text (backtick-
    or bold-wrapped, e.g. "using the `numeric_aggregate` tool"), falling back
    to matching the JSON's keys against each tool's own parameters if no tool
    is named explicitly. When multiple tools match equally (e.g. ft_search and
    ft_aggregate both just need {index, query}) and the given args don't
    include any compute-flavored parameter, tools that require one to do
    anything useful are deprioritized rather than guessed at randomly.
    """
    mentioned = [m for m in _TOOL_NAME_MENTION_RE.findall(text) if m in tool_map]
    if mentioned:
        return mentioned[-1]

    candidates = []
    for name, tool in tool_map.items():
        schema = getattr(tool, "args_schema", None)
        if not isinstance(schema, dict):
            continue
        properties = set((schema.get("properties") or {}).keys())
        required = set(schema.get("required") or [])
        if set(args) <= properties and required <= set(args):
            candidates.append((name, properties))

    if len(candidates) == 1:
        return candidates[0][0]
    if len(candidates) > 1 and not (set(args) & _COMPUTE_FLAVORED_PARAMS):
        non_compute = [name for name, properties in candidates if not (properties & _COMPUTE_FLAVORED_PARAMS)]
        if len(non_compute) == 1:
            return non_compute[0]
    return None


def build_verbatim_call(name: str, args: dict, tool_map: dict) -> Optional[str]:
    """Serialize an {arg: value} dict back into "name(v1, v2, ...)" call syntax,
    using the tool's own schema for parameter order. Trailing unset optional
    params are simply omitted rather than padded with null; a gap before a
    later provided param is filled with null to keep positions aligned.
    """
    tool = tool_map.get(name)
    schema = getattr(tool, "args_schema", None) if tool else None
    properties = list((schema.get("properties") or {}).keys()) if isinstance(schema, dict) else []
    if not properties:
        return None
    last_present = max((i for i, p in enumerate(properties) if p in args), default=-1)
    if last_present < 0:
        return None
    tokens = [
        _format_verbatim_token(args[p]) if p in args else "null"
        for p in properties[: last_present + 1]
    ]
    return f"{name}({', '.join(tokens)})"


def _required_args_hint(name: str, tool_map: dict) -> str:
    """One-line reminder of a tool's real parameter names, for nudging a model
    that just failed a call with the wrong argument name(s) -- a blunt restatement
    of the accepted names is more reliably actionable for a weak local model than
    trusting it to parse a Pydantic validation error on its own.
    """
    tool = tool_map.get(name)
    schema = getattr(tool, "args_schema", None) if tool else None
    if not isinstance(schema, dict):
        return ""
    properties = list((schema.get("properties") or {}).keys())
    required = set(schema.get("required") or [])
    if not properties:
        return ""
    parts = [f"{p} (required)" if p in required else p for p in properties]
    return f" '{name}' accepts exactly these parameters: " + ", ".join(parts) + "."


def translate_json_tool_calls_to_verbatim(content: str, tool_map: dict) -> str:
    """Replace any fenced tool-call example in `content` with the actual
    VERBATIM_MODE syntax the user can type to run it for real -- whether the
    model showed it as a bare {"arg": value, ...} JSON blob or as a raw
    "FT.SEARCH idx query"-style command line (```json, ```sql, or no language
    tag at all; the fence content is tried both ways). Returns `content`
    unchanged if there's nothing translatable in it.
    """
    def _replace(match: re.Match) -> str:
        blob = match.group(1)

        call = None
        try:
            args = json.loads(blob)
        except json.JSONDecodeError:
            args = None
        if isinstance(args, dict) and "name" not in args:
            name = _resolve_tool_for_args(content, args, tool_map)
            if name is not None:
                call = build_verbatim_call(name, args, tool_map)

        if call is None:
            call = _translate_raw_command_line(blob, tool_map)

        if call is None:
            return match.group(0)
        return f"Send this to run it directly:\n{call}"

    return _CODE_FENCE_RE.sub(_replace, content)


BASE_SYSTEM_PROMPT = (
    "Be brief and succinct. Be truthful about your actions and responses. "
    "Limit examples to one or two. If the user asks about 'the data' or "
    "'the system', tell them to enable tool use to look it up."
)
# Single source of truth for the system prompt's opening line -- both entry
# points built their own version of this text independently and it had
# drifted (different wording, and the CLI's copy referenced a "Tool On"
# button that only exists in the web UI). This is the union of both
# versions' substantive content; each entry point may still prepend/append
# its own genuinely host-specific line (see agent.py's and app.py's chat
# nodes) rather than forking the shared text again.

DFLY_TOOL_SYSTEM_NOTE = (
    "\nTool routing:\n"
    "- Self-contained turns only: tool mode deliberately keeps almost no history, so a request "
    "that only makes sense by assuming what a vague reference ('try again', 'same but for X', "
    "'redo that', 'what about Y') pointed to earlier is not something to guess at. If you are "
    "not confident what's being asked from the current message alone, call no tools and reply "
    "with exactly: \"In tool mode, I rely on you to provide clear and full instructions, and I "
    "deliberately forget past queries so that I do not risk making any assumptions. Please ask "
    "again in full.\"\n"
    "- sql_query(sql): DEFAULT — try this first for any data question. Ordinary SQL "
    "(SELECT ... FROM <table> WHERE ... GROUP BY ...) against the indexes as tables; "
    "run SHOW TABLES / DESCRIBE <table> first if unsure what's available. "
    "Only fall back to the tools below if sql_query can't express the question (e.g. "
    "full-text search, sampling, listing distinct tag values) or repeatedly fails.\n"
    "- help: only if the user explicitly asks for help or seems stuck — not by default.\n"
    "- sample_data(index): example records, no query needed.\n"
    "- tag_values(index, field): distinct values of a TAG field ('what types/kinds of X').\n"
    "- numeric_aggregate: COUNT/SUM/AVG/MIN/MAX, optional group_by/filters "
    "('total X', 'X by Y', 'highest/lowest X').\n"
    "- search_text(index, field, phrase): full-text search, no query syntax needed.\n"
    "- review_rating_counts: positive vs negative review counts by rating.\n"
    "- If you can't resolve the question yourself after reasonable attempts, tell the user "
    "they can run a tool directly themselves instead: tool_name(args), and it will execute "
    "verbatim.\n"
    "Once a tool result answers the question, stop calling tools and answer in prose.\n"
)

# Appended only for the browser channel, which is the only one with this literal
# button -- DFLY_TOOL_SYSTEM_NOTE itself stays channel-agnostic on purpose (see
# the comment above it): a UI-specific reference baked into shared text already
# caused this exact bug once (the CLI's old copy referencing a "Tool On" button
# that only exists in the web UI), so the fix this time keeps the shared text
# free of any host-specific detail and makes the one genuinely host-specific
# line something each caller opts into, not something it has to remember to
# strip back out.
BROWSER_TOOLS_FORM_HINT = (
    "- This web session also has a 'Tools Form' button that does the same thing "
    "without typing a raw call.\n"
)
        
_DFLY_MCP_DIR = Path(__file__).resolve().parent.parent / "mcp"
_dfly_mcp_env: Optional[dict[str, str]] = None
_dfly_mcp_client: Optional[MultiServerMCPClient] = None
_dfly_mcp_exit_stack: Optional[AsyncExitStack] = None
_dfly_tools = None


def _configure_dfly_mcp(host: str, port: int, username: Optional[str], password: Optional[str], use_tls: bool) -> None:
    """Record the Dragonfly connection the MCP server subprocess should use.

    Call once at startup so the on-demand tool loader below connects the MCP
    server to the same instance as the rest of the agent.
    """
    global _dfly_mcp_env
    env = dict(os.environ)
    env["DRAGONFLY_HOST"] = host
    env["DRAGONFLY_PORT"] = str(port)
    if username:
        env["DRAGONFLY_USERNAME"] = username
    if password:
        env["DRAGONFLY_PASSWORD"] = password
    # mcp/config.py reads DRAGONFLY_SSL / DRAGONFLY_SSL_CA_CERTS, not this
    # module's DRAGONFLY_SSL_CA_CERT -- translate explicitly rather than
    # relying on the dict(os.environ) copy above, which passes the wrong
    # names through unchanged and leaves the subprocess on plaintext.
    env["DRAGONFLY_SSL"] = "true" if use_tls else "false"
    env["DRAGONFLY_SSL_CERT_REQS"] = DRAGONFLY_SSL_CERT_REQS
    if DRAGONFLY_SSL_CA_CERT:
        env["DRAGONFLY_SSL_CA_CERTS"] = DRAGONFLY_SSL_CA_CERT
    _dfly_mcp_env = env

_mcp_lock = asyncio.Lock()

async def _get_dfly_tools(force_restart: bool = False):
    global _dfly_mcp_client, _dfly_mcp_exit_stack, _dfly_tools

    async with _mcp_lock:
        # Check if we need to initialize or restart the server
        if force_restart or _dfly_tools is None:
            # Tear down the previous session, if any -- this is what actually
            # kills the dfly-mcp subprocess (see below for why the client
            # itself no longer owns that).
            if _dfly_mcp_exit_stack is not None:
                try:
                    await _dfly_mcp_exit_stack.aclose()
                except Exception:
                    # Suppress AnyIO task-scope errors during forced restarts across tasks
                    pass
                finally:
                    _dfly_mcp_exit_stack = None
                    _dfly_mcp_client = None
                    _dfly_tools = None

            # 1. Instantiate the MultiServerMCPClient directly (NOT via enter_async_context)
            #    Launch the already-built venv binary rather than `uv run --project .`:
            #    `uv run` rebuilds the local package on every single invocation, and
            #    concurrent chat requests racing that rebuild against the same .venv
            #    intermittently failed with "Expected a Python module at ...". Run
            #    rebuild_dfly_mcp() explicitly (e.g. after editing mcp/ source) to
            #    pick up changes.
            _dfly_mcp_client = MultiServerMCPClient({
                "dragonfly": {
                    "command": str(_DFLY_MCP_DIR / ".venv" / "bin" / "dfly-mcp"),
                    "args": [],
                    "cwd": str(_DFLY_MCP_DIR),
                    "env": _dfly_mcp_env,
                    "transport": "stdio",
                }
            })

            # 2. Open ONE MCP session and hold it open (via the exit stack)
            #    until the next force_restart, instead of calling
            #    client.get_tools(): tools built that way each open a fresh
            #    session on every call -- for a stdio transport that means
            #    spawning a brand-new dfly-mcp subprocess per tool call, not
            #    just at startup/rebuild. With DFLY_TOOL_MAX_ROUNDS rounds of
            #    tool use per chat turn, that was respawning the process
            #    constantly. load_mcp_tools(session) instead binds every
            #    returned tool to this one persistent session.
            #    Trade-off: if the subprocess dies mid-session, tool calls
            #    fail until an explicit rebuild (POST .../mcp_rebuild) forces
            #    a fresh one -- there's no per-call auto-reconnect anymore.
            _dfly_mcp_exit_stack = AsyncExitStack()
            session = await _dfly_mcp_exit_stack.enter_async_context(_dfly_mcp_client.session("dragonfly"))
            _dfly_tools = await load_mcp_tools(session)

        return _dfly_tools


async def rebuild_dfly_mcp() -> str:
    """Rebuild the dfly-mcp venv from current source and restart the MCP client.

    Call this on demand (e.g. after editing files under mcp/) -- normal tool
    calls no longer rebuild automatically, see _get_dfly_tools above.
    """
    proc = await asyncio.create_subprocess_exec(
        "uv", "sync", "--project", str(_DFLY_MCP_DIR),
        cwd=str(_DFLY_MCP_DIR),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    stdout, _ = await proc.communicate()
    output = stdout.decode(errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"uv sync failed (exit {proc.returncode}):\n{output}")
    await _get_dfly_tools(force_restart=True)
    return output

TOOL_LOG_PROMPT_VECTOR_FIELD    = "prompt_vector"
TOOL_LOG_REASONING_VECTOR_FIELD = "reasoning_vector"
VECTOR_FIELD_ATTRS = {"algorithm": "flat", "dims": EMBEDDING_DIMS, "distance_metric": "cosine", "datatype": "float32"}

# The tool-use log's search index; open_memory keeps the live index matching it.
TOOL_LOG_SCHEMA = SearchIndexSchema.from_dict({
    "index": {"name": TOOL_LOG_INDEX_NAME, "prefix": TOOL_LOG_KEY_PREFIX, "storage_type": "hash"},
    "fields": [
        *({"name": n, "type": "tag"} for n in ("tool", "success", "user_id", "session_id", "shape_key", "curated")),
        *({"name": n, "type": "text"} for n in ("args", "shape", "error", "prompt", "reasoning", "think")),
        {"name": "ts", "type": "numeric", "attrs": {"sortable": True}},
        {"name": TOOL_LOG_PROMPT_VECTOR_FIELD, "type": "vector", "attrs": VECTOR_FIELD_ATTRS},
        {"name": TOOL_LOG_REASONING_VECTOR_FIELD, "type": "vector", "attrs": VECTOR_FIELD_ATTRS},
    ],
})


def _embed(vectorizer: HFTextVectorizer, text: str) -> bytes:
    return np.array(vectorizer.embed(text), dtype=np.float32).tobytes()


# ----------------------------------------------------------------------
# SQL shape extraction + live-schema correlation.
#
# A logged sql_query call records the literal query that succeeded, which
# only helps a future prompt that wants the exact same values. sql_shape()
# reduces it to a reusable template (table/columns/clause structure kept,
# every literal collapsed to a placeholder) so a differently-worded but
# structurally similar question can reuse it as a blueprint. resolve_shape()
# then checks that blueprint's table/columns still exist in the live index
# metadata before it's ever shown to the model -- a shape logged weeks ago
# may reference a table that's since been renamed or dropped, and handing
# that to the model as a "prior successful pattern" would be actively
# misleading instead of merely unhelpful.
# ----------------------------------------------------------------------

# Index names may contain ':' (e.g. "idx:battle_v11"), but sqlglot treats a
# bare ':' as the start of a named-parameter placeholder -- mask any
# colon-containing name right after FROM/INTO/UPDATE before parsing, restore
# it after. INTO/UPDATE matter here too, not just for sql_shape()'s SELECT
# text: sql_query_confirmation_message() (below) parses INSERT/UPDATE
# statements as well, to recognize a write before the round loop ever calls
# the tool.
_FROM_TABLE_RE = re.compile(
    r"(\bFROM\s+|\bINTO\s+|\bUPDATE\s+)([A-Za-z0-9_]+(?::[A-Za-z0-9_]+)+)", re.IGNORECASE
)


def _mask_colon_table(sql: str) -> tuple[str, dict]:
    mapping: dict[str, str] = {}

    def repl(m: re.Match) -> str:
        placeholder = f"__tbl{len(mapping)}__"
        mapping[placeholder] = m.group(2)
        return m.group(1) + placeholder

    return _FROM_TABLE_RE.sub(repl, sql), mapping


def _shape_literal(node: exp.Literal) -> exp.Expression:
    """Collapse a literal to a placeholder -- except a LIKE pattern, where the
    wildcard position (prefix vs. full-text match) is structure, not a value,
    so 'foo%' -> '?%' and '%foo%' -> '%?%' rather than a bare '?'."""
    parent = node.parent
    if isinstance(parent, exp.Like) and node is parent.expression and node.is_string:
        text = node.this
        prefix = "%" if text.startswith("%") else ""
        suffix = "%" if text.endswith("%") and len(text) > 1 else ""
        return exp.Literal.string(f"{prefix}?{suffix}")
    return exp.Placeholder()


def sql_shape(sql: str) -> str:
    """Reduce a query to its structural template. Table, columns, and clause
    structure stay intact; every literal value -- string, number, LIMIT/OFFSET
    count, IN-list contents -- collapses to a placeholder, and an IN list
    collapses to a single '?' regardless of arity."""
    masked_sql, table_mapping = _mask_colon_table(sql)
    parsed = sqlglot.parse_one(masked_sql)

    def _walk(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.In):
            node.set("expressions", [exp.Placeholder()])
            return node
        if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal):
            return exp.Placeholder()
        if isinstance(node, exp.Literal):
            return _shape_literal(node)
        return node

    shaped = parsed.transform(_walk)
    text = shaped.sql()
    for placeholder, real_name in table_mapping.items():
        text = text.replace(placeholder, real_name)
    return text


def _shape_references(shape_sql: str) -> tuple[str, list[str]]:
    """Pull the table and column names a shape references."""
    masked_sql, table_mapping = _mask_colon_table(shape_sql)
    parsed = sqlglot.parse_one(masked_sql)
    from_exp = parsed.args.get("from_")
    table = table_mapping.get(from_exp.this.name, from_exp.this.name)

    # SELECT aliases ("COUNT(*) AS cnt") aren't table columns -- sqlglot has no
    # schema binding, so it parses a later "ORDER BY cnt" as exp.Column(cnt)
    # same as a real field reference. Without this exclusion a valid shape
    # gets rejected below for "missing" a column that was never real to begin
    # with.
    aliases = {e.alias for e in parsed.expressions if isinstance(e, exp.Alias)}
    columns = sorted({c.name for c in parsed.find_all(exp.Column)} - aliases)
    return table, columns


async def _fetch_schema(redis_client, table: str) -> IndexSchema:
    """FT.INFO over agent.py's own async, reconnect-resilient client, parsed
    by dragonfly_sql.schema's pure parser -- parse_ft_info touches no client
    at all, so the sync/async split between this client and
    dragonfly_sql.schema.fetch_schema (which issues its own synchronous
    FT.INFO call) never has to be bridged: only the parsing half is shared."""
    raw = await redis_client.execute_command("FT.INFO", table)
    return parse_ft_info(raw)


async def resolve_shape(redis_client, shape_sql: str) -> dict:
    """Correlate a shape's table/columns against live index metadata. Returns
    {"ok": True, "table": <live table>} if they resolve directly, or after a
    *unique* remap to another live table whose schema is a superset of what
    the shape references. Returns {"ok": False, "table", "columns",
    "candidates", "live_tables", "schema_fetch_failed"} otherwise --
    candidates is empty if nothing matches, or has >1 entries if the remap is
    ambiguous. Either False case means: don't guess, ask the user.

    `schema_fetch_failed` distinguishes *why* ok is False: True means FT._LIST
    or FT.INFO itself errored (e.g. a connection blip) so "no match" was never
    actually proven -- as opposed to every lookup succeeding and genuinely
    finding none. A caller that drops a hint on ok=False should treat these
    two cases differently; collapsing them is what let a transient Dragonfly
    hiccup look identical to a shape whose table was really dropped."""
    table, columns = _shape_references(shape_sql)
    try:
        live_tables = sorted(
            n for n in (await redis_client.execute_command("FT._LIST")) if not n.startswith(INDEX_NAMESPACE)
        )
    except Exception:
        return {"ok": False, "table": table, "columns": columns, "candidates": [],
                "live_tables": [], "schema_fetch_failed": True}

    fetch_failed = False
    resolved_table = _resolve_name(table, {t: None for t in live_tables})
    if resolved_table:
        try:
            field_types = (await _fetch_schema(redis_client, resolved_table)).field_types
        except Exception:
            field_types = {}
            fetch_failed = True
        if all(_resolve_name(c, field_types) is not None for c in columns):
            return {"ok": True, "table": resolved_table}

    candidates = []
    for t in live_tables:
        try:
            field_types = (await _fetch_schema(redis_client, t)).field_types
        except Exception:
            fetch_failed = True
            continue
        if columns and all(_resolve_name(c, field_types) is not None for c in columns):
            candidates.append(t)

    if len(candidates) == 1:
        return {"ok": True, "table": candidates[0], "remapped_from": table}

    return {"ok": False, "table": table, "columns": columns, "candidates": candidates,
            "live_tables": live_tables, "schema_fetch_failed": fetch_failed}


def _shape_key(tool_name: str, shape: str) -> str:
    """Exact-match TAG key for a (tool, shape) pair, so _shape_success_count()
    can count occurrences precisely -- the free-text `shape` field itself
    stays TEXT (tokenized/fuzzy) since that's what makes it useful for the
    KNN prompt-similarity search; a hash sidesteps both RediSearch TAG's
    comma-as-separator quirk and query-syntax escaping for a string that's
    itself SQL full of punctuation."""
    return hashlib.sha1(f"{tool_name}:{shape}".encode()).hexdigest()


async def _shape_success_count(redis_client, tool_name: str, shape: str) -> int:
    """How many times this exact (tool, shape) pair has succeeded -- the
    evidence a hint's wording scales with. Not bounded by TOOL_LOG_HINT_LIMIT
    (that caps how many *rows* a KNN search returns, not how many successes
    exist for one shape), so a shape used 50 times still reports ~50 even
    though only its 3 nearest-neighbor rows were ever fetched."""
    try:
        raw = await redis_client.execute_command(
            "FT.SEARCH", TOOL_LOG_INDEX_NAME,
            f"(@success:{{1}}) (@shape_key:{{{_shape_key(tool_name, shape)}}})",
            "LIMIT", "0", "0",
        )
        return int(raw[0])
    except Exception:
        return 0


async def _record_decision(redis_client, tool_name: str, shape: str, success: bool, curated: bool) -> None:
    """Write the (tool, shape) trust signal down as an explicit, durable,
    browsable record -- the same signal the hint-injection path in
    _run_tool_chat already reads live from _shape_success_count() when it
    decides how strongly to word a hint. This is a human-facing projection of
    that signal (the /librarian Decisions card), not a new input to it: nothing
    here changes what the model sees mid-tool-loop.

    The writes are HSETNX-then-HINCRBY so create-or-bump is one idempotent
    pass -- first_confirmed_at/corrections/last_corrected_at are seeded exactly
    once, repeated calls only move the tally forward, and there's no
    read-modify-write branch for two concurrent tool calls on the same shape to
    interleave into a lost update.

    A `curated` call is authoritative immediately: the data librarian vetted
    that query by hand, which is better evidence than any count of organic
    successes, so it skips TOOL_LOG_CONFIDENT_COUNT entirely and records
    status "librarian_approved". The organic path has no such vetting, so it
    waits for the threshold the hint wording already trusts. An entry that
    reached librarian_approved is never written back down to "confirmed" --
    a human's explicit judgment shouldn't be overwritten by the machinery that
    exists to approximate it.

    A failure only ever increments an entry that already exists: a failure
    alone is not evidence of a pattern worth recording, only evidence against
    one already recorded.
    """
    key = f"{DECISION_KEY_PREFIX}{_shape_key(tool_name, shape)}"
    now = time.time()
    if not success:
        if await redis_client.exists(key):
            await redis_client.hincrby(key, "corrections", 1)
            await redis_client.hset(key, "last_corrected_at", now)
        return
    if curated:
        status = "librarian_approved"
    else:
        if await _shape_success_count(redis_client, tool_name, shape) < TOOL_LOG_CONFIDENT_COUNT:
            return
        # hget on a missing key returns None, so `or b""` keeps _decode_str off None.
        if _decode_str(await redis_client.hget(key, "status") or b"") == "librarian_approved":
            return
        status = "confirmed"
    await redis_client.hsetnx(key, "first_confirmed_at", now)
    await redis_client.hsetnx(key, "corrections", 0)
    await redis_client.hsetnx(key, "last_corrected_at", "")
    await redis_client.hincrby(key, "confirmations", 1)
    await redis_client.hset(key, mapping={
        "tool": tool_name,
        "shape": shape,
        "status": status,
        "last_confirmed_at": now,
    })


async def _log_tool_use(
    redis_client,
    vectorizer: HFTextVectorizer,
    user_id: str,
    session_id: str,
    tool_name: str,
    args: dict,
    success: bool,
    error: Optional[str],
    prompt: str,
    reasoning: str,
    shape: Optional[str] = None,
    curated: bool = False,
    result: Optional[str] = None,
    think: Optional[str] = None,
) -> Optional[str]:
    """Record one MCP tool invocation as a searchable hash, embedding both the
    triggering prompt and the model's own reasoning that led to this tool call —
    so _find_similar_tool_use() can later surface prior successful calls for
    similar requests (FT.SEARCH / FT.AGGREGATE over TOOL_LOG_INDEX_NAME).

    `shape` is the sql_shape()-reduced template for a sql_query call (None
    for every other tool, or if shape extraction failed) -- it's what
    _find_similar_tool_use()'s consumers correlate against live schema before
    reusing it as a blueprint, kept separate from `args` which stays the
    literal record of what was actually called.

    `curated` marks a data-librarian-confirmed entry (see log_librarian_sample)
    -- unlike organic entries, these skip TOOL_LOG_TTL_SECONDS entirely, since
    they're deliberately-vetted seed examples, not ephemeral chat history that
    should age out.

    `result` is the tool's raw (pre-LLM-summary) response text, truncated to
    TOOL_LOG_RESULT_MAX_CHARS -- stored so a "view raw" link can later show
    exactly what the tool returned, unfiltered by any model interpretation.

    `think` is the model's raw <think>...</think> chain-of-thought for this
    call, if any (see _split_think_block) -- stored as plain text for the
    same "view raw" debugging purpose as `result`, deliberately *not*
    embedded: chain-of-thought is noisy, exploratory prose that would dilute
    reasoning_vector's similarity signal rather than sharpen it, so
    _find_similar_tool_use keeps matching on `reasoning` alone.

    Returns the entry's id (the toollog: key's uuid suffix) that link would
    target, or None if logging failed/was skipped -- callers must treat a
    None return the same as "no link available", never raise on it.
    """
    try:
        reasoning_text = reasoning.strip() or f"{tool_name} {json.dumps(args, default=str)}"
        loop = asyncio.get_running_loop()
        prompt_vec, reasoning_vec = await loop.run_in_executor(
            None, lambda: (_embed(vectorizer, prompt), _embed(vectorizer, reasoning_text))
        )
        entry_id = str(uuid.uuid4())
        key = f"{TOOL_LOG_KEY_PREFIX}{entry_id}"
        result_text = (result or "")[:TOOL_LOG_RESULT_MAX_CHARS]
        await redis_client.hset(key, mapping={
            "tool": tool_name,
            "user_id": user_id,
            "session_id": session_id,
            "args": json.dumps(args, default=str),
            "shape": shape or "",
            "shape_key": _shape_key(tool_name, shape) if shape else "",
            "curated": "1" if curated else "0",
            "success": "1" if success else "0",
            "error": error or "",
            "prompt": prompt,
            "reasoning": reasoning_text,
            "think": think or "",
            "result": result_text,
            "ts": time.time(),
            TOOL_LOG_PROMPT_VECTOR_FIELD: prompt_vec,
            TOOL_LOG_REASONING_VECTOR_FIELD: reasoning_vec,
        })
        if TOOL_CALL_STDOUT_LOG:
            print(f"\n\n[_log_tool_use] tool: {tool_name}, \nargs: {args}, \nsuccess: {"1" if success else "0"}, \nerror: {error}, \nprompt: {prompt}, \nreasoning: {reasoning_text} \n\n")
        if not curated:
            await redis_client.expire(key, TOOL_LOG_TTL_SECONDS)
        if shape:
            try:
                await _record_decision(redis_client, tool_name, shape, success, curated)
            except Exception:
                pass  # this function's whole body is one try/except returning None, so an unguarded ledger bug would report the tool-log write as failed -- breaking "view raw" links -- even though that write succeeded
        return entry_id
    except Exception:
        return None  # logging must never break the tool-chat flow


async def log_librarian_sample(redis_client, vectorizer: HFTextVectorizer, prompt: str, sql: str) -> str:
    """Record a data-librarian-confirmed question/query pair as a permanent,
    curated seed for the tool-log corpus that _correlated_sql_hints() and
    _shape_success_count() draw on -- the same mechanism organic successful
    sql_query calls feed, just deliberately seeded instead of waiting on
    real usage to accumulate it. A curated entry counts toward a shape's
    success count exactly like an organic one (see _shape_success_count),
    which is the intended effect: it directly targets the failure mode seen
    in practice -- a weak model picking a plausible-sounding but wrong table
    -- since the shape it seeds carries the correct table/columns for that
    kind of question.

    Callers MUST have already re-run `sql` for real via the actual sql_query
    tool and confirmed it succeeds right now -- this function trusts that and
    always logs success=True; it does not execute anything itself. Logging an
    unverified query as a "success" would corrupt exactly the signal
    resolve_shape()/_correlate_sql_hits() depend on. Raises if `sql` doesn't
    even parse into a shape (unlike _log_tool_use's organic path, which
    swallows that silently) so the librarian UI can show a clear error
    instead of silently accepting a bad entry.
    """
    shape = sql_shape(sql)
    await _log_tool_use(
        redis_client, vectorizer, DATA_LIBRARIAN_USERNAME, DATA_LIBRARIAN_USERNAME,
        "sql_query", {"sql": sql}, True, None, prompt,
        "Confirmed by the data librarian as a correct example for this question.",
        shape=shape, curated=True,
    )
    return shape


async def _find_similar_tool_use(
    redis_client, vectorizer: HFTextVectorizer, prompt: str, user_id: str
) -> list[dict]:
    """Hybrid-search (text + vector, FT.HYBRID) prior successful tool calls
    whose triggering prompt was similar to this one -- semantically (the
    prompt vector) or lexically (a shared literal like a table or column
    name the embedding smears). Fusion is RRF: the tool-log corpus is small
    and TTL'd, so a LINEAR blend's min-max normalization would let one
    outlier candidate rescale the whole ranking, and nothing downstream
    reads a numeric confidence -- only relative order matters (see
    _format_sql_hint_line, which reads _shape_success_count()'s true total,
    not this search's score).

    `user_id` scopes hints to this account's own history plus the data
    librarian's curated seed examples -- fixing a real leak in the old pure-
    KNN version, which searched @success:{1} with no ownership check at all,
    so one account's successful SQL shapes (real table/column names
    included) could surface as "strongly preferred" hints for anyone else.
    FT.HYBRID's FILTER doesn't restrict candidates on this Dragonfly build
    (verified empirically -- see hybrid.py's module docstring), so both the
    success flag and the ownership check happen client-side via hybrid_keep,
    exactly where the old code's distance threshold did.
    """
    if TOOL_CALL_STDOUT_LOG:
        print("\n\n[_find_similar_tool_use] called...\n", flush=True)

    if not prompt.strip():
        return []
    try:
        loop = asyncio.get_running_loop()
        vec = await loop.run_in_executor(None, _embed, vectorizer, prompt)
        candidates = await hybrid_search(
            redis_client, TOOL_LOG_INDEX_NAME,
            text=prompt, vector_field=TOOL_LOG_PROMPT_VECTOR_FIELD, vector=vec,
            fusion=RRF(constant=60),
            load_fields=["tool", "args", "shape", "success", "user_id", "curated"],
            limit=max(TOOL_LOG_HINT_LIMIT * 5, 20),
        )
    except Exception as e:
        if TOOL_CALL_STDOUT_LOG:
            print(f"\n\n[_find_similar_tool_use] called... EXCEPTION: {e}\n", flush=True)
        return []

    def _owned(hit) -> bool:
        f = hit.fields
        return (
            f.get("success") == "1"
            and bool(f.get("tool"))
            and (f.get("user_id") == user_id or f.get("curated") == "1")
        )

    hits = [
        {
            "tool": h.fields["tool"],
            "args": h.fields.get("args", "{}"),
            "shape": h.fields.get("shape") or None,
            "score": h.score,
        }
        for h in hybrid_keep(candidates, where=_owned, limit=TOOL_LOG_HINT_LIMIT)
    ]

    if TOOL_CALL_STDOUT_LOG:
        print(f"\n\n[_find_similar_tool_use] hits: {hits}\n", flush=True)

    return hits


async def _correlate_sql_hits(redis_client, hits: list[dict]) -> list[dict]:
    """Narrow already-fetched _find_similar_tool_use() hits to sql_query ones
    validated against live index metadata via resolve_shape() -- a shape
    whose table or columns no longer exist is dropped rather than shown as if
    it were still a trustworthy pattern. Returns deduplicated
    {"shape": ..., "count": ...} dicts (table remapped where resolve_shape
    found a unique live match), sorted by count descending -- `count` is the
    true total success count for that (tool, shape) pair via
    _shape_success_count(), NOT how many of these ≤TOOL_LOG_HINT_LIMIT rows
    happened to mention it, so a shape used 50 times still reports ~50 even
    though only its 3 nearest-neighbor rows were ever fetched here. This is
    the evidence a hint's wording strength scales with: more corroborating
    history should read as a stronger suggestion, not just the same hint
    shown again.
    """
    resolved: dict[str, int] = {}
    for hit in hits:
        if hit.get("tool") != "sql_query" or not hit.get("shape"):
            continue
        try:
            result = await resolve_shape(redis_client, hit["shape"])
            if result.get("schema_fetch_failed"):
                # The live lookup itself errored rather than cleanly finding no
                # match -- likely a transient connection blip (see resolve_shape's
                # docstring), so one retry before treating this hit as stale.
                result = await resolve_shape(redis_client, hit["shape"])
        except Exception as e:
            result = {"ok": False, "schema_fetch_failed": True, "error": str(e)}
        if not result.get("ok"):
            if TOOL_CALL_STDOUT_LOG:
                reason = ("live schema lookup unavailable" if result.get("schema_fetch_failed")
                          else "table/columns no longer match live schema")
                print(f"[sql hint dropped] shape={hit['shape']!r} reason={reason}"
                      + (f" ({result['error']})" if result.get("error") else ""), flush=True)
            continue
        shape = hit["shape"]
        if remapped_from := result.get("remapped_from"):
            shape = shape.replace(remapped_from, result["table"])
        if shape in resolved:
            continue
        resolved[shape] = await _shape_success_count(redis_client, "sql_query", hit["shape"])
    return [
        {"shape": shape, "count": count}
        for shape, count in sorted(resolved.items(), key=lambda kv: kv[1], reverse=True)
    ]


async def _correlated_sql_hints(
    redis_client, vectorizer: HFTextVectorizer, prompt: str, user_id: str
) -> list[dict]:
    """_find_similar_tool_use() + _correlate_sql_hits() in one call, for
    callers that don't already have the raw hits on hand."""
    hits = await _find_similar_tool_use(redis_client, vectorizer, prompt, user_id)
    return await _correlate_sql_hits(redis_client, hits)


def _format_sql_hint_line(hint: dict) -> str:
    count = hint["count"]
    if count >= TOOL_LOG_CONFIDENT_COUNT:
        note = f"succeeded {count}x — strongly prefer this pattern"
    elif count > 1:
        note = f"succeeded {count}x"
    else:
        note = "succeeded once before"
    return f"- {hint['shape']}  ({note})"


def _sql_hint_message(hints: list[dict], *, after_failure: bool) -> str:
    confident = any(h["count"] >= TOOL_LOG_CONFIDENT_COUNT for h in hints)
    if after_failure:
        header = "A previous tool call failed. Prior successful query shape(s) for similar questions:\n"
    elif confident:
        header = ("This query shape has a strong track record on similar questions — use it unless it "
                  "clearly doesn't fit (fill in the actual values this question needs):\n")
    else:
        header = ("A similar past question was answered successfully with this query shape "
                  "(fill in the actual values this question needs):\n")
    return header + "\n".join(_format_sql_hint_line(h) for h in hints)


async def _delete_tool_log_for_session(redis_client, session_id: str) -> None:
    """Remove tool-use log hashes tagged with this session_id, so deleting a
    session doesn't leave orphaned entries under the shared toollog: prefix."""
    try:
        raw = await redis_client.execute_command(
            "FT.SEARCH", TOOL_LOG_INDEX_NAME,
            str(Tag("session_id") == session_id),
            "NOCONTENT", "LIMIT", "0", "1000",
            "DIALECT", "2",
        )
        keys = [k.decode() if isinstance(k, bytes) else k for k in raw[1:]]
        if keys:
            await redis_client.delete(*keys)
    except Exception:
        pass  # log cleanup must never break session deletion


def _extract_balanced_json(text: str, start: int) -> Optional[str]:
    """Return the balanced {...} substring beginning at index `start`."""
        
    if TOOL_CALL_STDOUT_LOG:
        print(f"\n\n[_extract_balanced_json] called... text: {text}\n", flush=True)

    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


def _parse_json_object(text: str) -> Optional[dict]:
    """Parse a JSON object from LLM output that may be wrapped in prose or a
    markdown code fence (```json ... ```) despite being asked for raw JSON —
    some local models do this regardless of instruction.
    """
    if TOOL_CALL_STDOUT_LOG:
        print(f"\n\n[_parse_json_object] called... text: {text}\n", flush=True)

    start = text.find("{")
    if start == -1:
        return None
    blob = _extract_balanced_json(text, start)
    if not blob:
        return None
    try:
        return json.loads(blob)
    except json.JSONDecodeError:
        return None

# content gets forward to this function from the tool calling sequence and is the ai_agent.content
    """Recover a tool call emitted as plain text instead of a structured
    tool_calls entry — some local models fall back to writing
    `{"name": ..., "arguments": {...}}` as ordinary content when the serving
    stack doesn't wire up tool-call parsing for that model. A well-formed
    match against a known tool is treated as if it had come through
    tool_calls.
    """
# This model has also been observed wrapping the call in literal
# <tool_response>...</tool_response> tags around a JSON *array* of one
# object, using "type" instead of "name" for the tool identifier -- e.g.
# `<tool_response>[{"type": "sql_query", "arguments": {"sql": "..."}}]</tool_response>`.
# Strip the wrapper (if present) and accept "type" as an alias for "name" so a
# real, well-formed call in that shape isn't mistaken for the model just
# answering directly -- which used to burn the forced-retry budget and push
# the model toward hallucinating a fake tool error instead of ever actually
# running the query.
_TOOL_RESPONSE_TAG_RE = re.compile(r"<tool_response>\s*(.*?)\s*</tool_response>", re.DOTALL | re.IGNORECASE)
_TOOL_CALL_JSON_KEY_RE = re.compile(r'\{\s*"(?:name|type)"\s*:')


def _tool_call_from_dict(data: dict, tool_map: dict) -> Optional[dict]:
    name = data.get("name") or data.get("type")
    arguments = data.get("arguments") or data.get("args") or {}
    if name not in tool_map or not isinstance(arguments, dict):
        return None
    return {
        "name": name,
        "args": arguments,
        "id": f"fallback-{uuid.uuid4()}",
        "type": "tool_call"
    }


def _parse_fallback_tool_call(content: str, tool_map: dict) -> Optional[dict]:
    if TOOL_CALL_STDOUT_LOG:
        print(f"\n\n[_parse_fallback_tool_call] called... content: {content}\n", flush=True)

    if not content:
        return None

    wrapped = _TOOL_RESPONSE_TAG_RE.search(content)
    body = wrapped.group(1) if wrapped else content

    stripped = body.strip()
    if stripped.startswith("["):
        try:
            items = json.loads(stripped)
        except json.JSONDecodeError:
            items = None
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    call = _tool_call_from_dict(item, tool_map)
                    if call is not None:
                        return call
            return None

    if "{" not in body:
        return None

    match = _TOOL_CALL_JSON_KEY_RE.search(body)
    if not match:
        return None

    blob = _extract_balanced_json(body, match.start())
    if not blob:
        return None

    try:
        data = json.loads(blob)
    except json.JSONDecodeError:
        return None

    return _tool_call_from_dict(data, tool_map)


async def _ainvoke_with_retry(llm, messages, retries: int = 2, base_delay: float = 1.5):
    """Invoke the LLM, retrying a few times with backoff on a transient
    "server busy" error. Observed in practice: the local model server has a
    single serialized execution slot, and a background memory-extraction call
    (extract_and_store, fired-and-forgotten a few turns into every session)
    can still be running against it when the user's next message comes in,
    producing openai.InternalServerError 503 "text_generation_busy" -- not a
    real failure, just a slot contention that a short retry usually clears.
    Any other exception, or exhausting retries, is re-raised as-is; the caller
    (ultimately app.py's chat_message route) is responsible for turning that
    into a clean JSON error response instead of letting it crash uncaught.
    """
    for attempt in range(retries + 1):
        try:
            return await llm.ainvoke(messages)
        except Exception as e:
            is_busy = "busy" in str(e).lower()
            if not is_busy or attempt == retries:
                raise
            if TOOL_CALL_STDOUT_LOG:
                print(f"[llm retry] server busy, retrying in {base_delay * (attempt + 1):.1f}s "
                      f"(attempt {attempt + 1}/{retries})", flush=True)
            await asyncio.sleep(base_delay * (attempt + 1))


async def _force_final_answer(
    llm: ChatOpenAI,
    messages: list[BaseMessage],
    tool_map: dict,
    nudge: str,
) -> tuple[str, int]:
    """Append `nudge` and invoke the model with tools unbound, so it becomes
    physically unable to call another tool and must produce a final answer.
    Shared exit path for every stuck-loop detector in _run_tool_chat.
    """
    if TOOL_CALL_STDOUT_LOG:
        print(f"\n\n[_force_final_answer] called... \nmessages: \n{messages}\nnudge: {nudge}\n", flush=True)

    messages.append(HumanMessage(content=nudge))
    final = await _ainvoke_with_retry(llm, messages)
    tokens = (final.usage_metadata or {}).get("total_tokens", 0)
    content = _truncate_at_special_token(final.content) if isinstance(final.content, str) else final.content
    content = content or EMPTY_RESPONSE_PLACEHOLDER
    # Even with tools unbound, a weak model may still write out an unexecuted
    # call — valid JSON, invalid JSON (e.g. bare variables instead of literals,
    # which is exactly the shape of content that lands here from the malformed-
    # tool-call retry path), or a raw JSON/code result blob — instead of real
    # prose. Don't let any of that leak through as the final answer to the user.
    looks_like_leaked_call_or_data = (
        _parse_fallback_tool_call(content, tool_map) is not None
        or "```" in content
        or bool(_TOOL_CALL_JSON_KEY_RE.search(content))
    )
    if looks_like_leaked_call_or_data:
        content = (
            "I wasn't able to complete this request — I kept running into errors "
            "and couldn't reach a reliable answer. Please try rephrasing it."
        )
    return content, tokens


# helps when tools are called in unexpected ways or have unexpected results:
# FastMCP masks a tool-raised exception into a normal-looking text result --
# "Error calling tool '<name>': <message>" (or just "Error calling tool
# '<name>'" when error-detail masking is on) -- instead of setting
# CallToolResult.isError, so it reaches _execute_and_sanitize_tool as a plain
# successful raw_output, never as a raised exception or an error-status
# ToolMessage. Detect that literal wrapping (see fastmcp's server.py
# call_tool exception handler) so a masked tool-level failure doesn't get
# treated -- and logged via _log_tool_use -- as a real success.
_MCP_MASKED_ERROR_RE = re.compile(r"^Error calling tool '[^']*'(:|$)")


async def _execute_and_sanitize_tool(tool, call: dict) -> tuple[ToolMessage, Optional[str]]:
    """Execute a single tool call, clean up payloads, and return status."""
    if TOOL_CALL_STDOUT_LOG:
        print(f"\n\n[_execute_and_sanitize_tool] called... \ntool: \n{tool}\ncall: \n{call}\n", flush=True)
    error: Optional[str] = None
    if tool is None:
        name = call.get("name") or call.get("tool") or "unknown"
        msg = ToolMessage(content=f"Unknown tool: {name}", tool_call_id=call.get("id"), status="error")
        return msg, msg.content

    try:
        # Extract arguments safely from call dict
        args = call.get("args") if isinstance(call.get("args"), dict) else {}
        
        # Invoke tool with args dict, passing tool_call_id separately if supported
        raw_output = await tool.ainvoke(args)

        # Normalize raw_output to a standard ToolMessage
        if isinstance(raw_output, ToolMessage):
            tool_msg = raw_output
        else:
            content_str = json.dumps(raw_output) if isinstance(raw_output, (dict, list)) else str(raw_output)
            tool_msg = ToolMessage(
                content=content_str,
                tool_call_id=call.get("id", f"call_{uuid.uuid4().hex[:8]}"),
                name=call.get("name", tool.name)
            )
            if isinstance(raw_output, list):
                texts = [b.get("text", "") for b in raw_output if isinstance(b, dict) and "text" in b]
                if any(_MCP_MASKED_ERROR_RE.match(t.strip()) for t in texts):
                    tool_msg.status = "error"

        # Safely clear heavy artifacts if attribute exists
        if hasattr(tool_msg, "artifact"):
            tool_msg.artifact = None

    except Exception as e:
        tool_msg = ToolMessage(
            content=f"Tool error: {e}", 
            tool_call_id=call.get("id", f"call_{uuid.uuid4().hex[:8]}"), 
            status="error"
        )

    if getattr(tool_msg, "status", None) == "error":
        error = str(tool_msg.content)

    return tool_msg, error

_SHOW_TABLES_RE = re.compile(r"^\s*SHOW\s+TABLES\b", re.IGNORECASE)


# sql_query's (mcp/src/dfly_mcp/tools/sql.py) GROUP BY cardinality refusal.
_CARDINALITY_GUARD_RE = re.compile(r"GROUP BY '([^']+)' would produce ~(\d+) groups, over the (\d+)-group guard")

_OVERRIDE_APPROVAL_RE = re.compile(
    r"^\s*(yes|y|yep|yeah|ok|okay|sure|override|run it|go ahead|proceed|do it)\b", re.IGNORECASE,
)


def _cardinality_override_key(user_id: str, session_id: str) -> str:
    return f"{CARDINALITY_OVERRIDE_KEY_PREFIX}{user_id}:{session_id}"


async def run_approved_cardinality_override(
    llm: ChatOpenAI, redis_client, vectorizer, user_id: str, session_id: str, user_msg: str,
    *, compiled_graph=None, config: Optional[RunnableConfig] = None,
    dataset_names: Optional[list[str]] = None,
) -> Optional[tuple[str, int, list[dict], str]]:
    """Called first thing in every chat node (web app, CLI, inbound MCP). If
    the session's last tool-mode turn stopped at sql_query's cardinality guard
    and `user_msg` approves, rerun that turn's question with the guard off and
    return _run_tool_chat's result; otherwise None. Any message clears the
    pending request, so it can't be approved later by an unrelated "ok"."""
    raw = await redis_client.execute_command("GETDEL", _cardinality_override_key(user_id, session_id))
    if raw is None or not _OVERRIDE_APPROVAL_RE.match(user_msg):
        return None
    pending = json.loads(raw)
    content, tokens, tool_log_refs, path = await _run_tool_chat(
        llm, pending["system_prompt"], [HumanMessage(content=pending["prompt"])],
        redis_client, vectorizer, user_id, session_id, pending["prompt"],
        compiled_graph=compiled_graph, config=config,
        role=await get_user_role(redis_client, user_id),
        dataset_names=dataset_names, allow_high_cardinality=True,
    )
    if isinstance(content, str):
        _, content = _split_think_block(content)
    return content, tokens, tool_log_refs, path


_STANDALONE_QUESTION_PROMPT = (
    "Rewrite the user's latest message as one self-contained question that can be answered "
    "without seeing the conversation: resolve pronouns and follow-ups like \"what about 2023?\" "
    "from the earlier turns, and keep every name, number and filter exactly as given. If the "
    "latest message already stands alone, return it unchanged. Output only the question."
)


async def rewrite_as_standalone_question(llm: ChatOpenAI, messages: list[BaseMessage], history_messages: int) -> str:
    """Assisted mode's proxy step: the tool loop only ever sees one question
    (tool mode's history is cut to TOOL_MODE_HISTORY_MESSAGES on purpose), so
    a follow-up has to carry its context into that question. With no earlier
    turns there is nothing to resolve and no LLM call is made."""
    *earlier, latest = messages
    earlier = [m for m in earlier if isinstance(m, (HumanMessage, AIMessage))][-history_messages:]
    if not earlier:
        return latest.content
    transcript = "\n".join(
        f"{'User' if isinstance(m, HumanMessage) else 'Assistant'}: {str(m.content)[:500]}" for m in earlier
    )
    resp = await _ainvoke_with_retry(llm, [
        SystemMessage(content=_STANDALONE_QUESTION_PROMPT),
        HumanMessage(content=f"Conversation so far:\n{transcript}\n\nLatest message: {latest.content}"),
    ])
    content = _truncate_at_special_token(resp.content) if isinstance(resp.content, str) else ""
    _, content = _split_think_block(content)
    return content.strip() or latest.content


def cardinality_override_question(guard_error: str) -> Optional[str]:
    """The question to put to the user when a tool error is sql_query's
    cardinality guard, else None."""
    m = _CARDINALITY_GUARD_RE.search(guard_error)
    if not m:
        return None
    field, groups, limit = m.groups()
    return (
        f"Answering this means grouping by '{field}', which gives about {groups} groups, "
        f"more than the {limit}-group limit, so I didn't run it. "
        'Reply "yes" to run it anyway, or narrow the question (for example, ask for the top 10).'
    )


async def _execute_scoped_tool(
    tool, call: dict, dataset_names: Optional[list[str]], allow_high_cardinality: bool = False,
) -> tuple[ToolMessage, Optional[str]]:
    """_execute_and_sanitize_tool, held to this session's selected datasets:
    a call naming any other table is refused, and a table listing (SHOW TABLES
    or a bare list_search_indexes) answers with the selection instead of every
    index on the server -- the model was offering the user all of them.

    sql_query's allow_high_cardinality is set from the user's approval only;
    a value the model supplies is dropped."""
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    if call.get("name") == "sql_query":
        args = {k: v for k, v in args.items() if k != "allow_high_cardinality"}
        if allow_high_cardinality:
            args["allow_high_cardinality"] = True
        call = {**call, "args": args}
    if not dataset_names:
        return await _execute_and_sanitize_tool(tool, call)
    call_id = call.get("id", f"call_{uuid.uuid4().hex[:8]}")
    scope_error = check_dataset_scope(call.get("name", ""), args, dataset_names)
    if scope_error:
        return ToolMessage(content=scope_error, tool_call_id=call_id, status="error"), scope_error
    lists_tables = (
        (call.get("name") == "sql_query" and _SHOW_TABLES_RE.match(args.get("sql") or ""))
        or (call.get("name") == "list_search_indexes" and not args.get("index"))
    )
    if lists_tables:
        return ToolMessage(content=json.dumps(dataset_names), tool_call_id=call_id, name=call.get("name")), None
    return await _execute_and_sanitize_tool(tool, call)


def compress_tool_result(content: str, *, max_rows: int = TOOL_RESULT_PROMPT_MAX_ROWS) -> str:
    """Cap the row count in a row-shaped tool result before it re-enters the
    prompt, so one large FT.AGGREGATE/FT.SEARCH/sql_query dump doesn't burn
    tokens and dilute the model's attention on rows it won't use.

    The true row count always survives the cap, under a `_truncated` key --
    silently presenting a partial result as complete is worse than a large
    result, since it invites the model to report the partial answer as the
    whole one (the same reasoning TOOL_LOG_RESULT_MAX_CHARS's docstring
    already applies to log storage; this is the equivalent for the copy that
    re-enters the prompt, not the copy kept for "view raw").

    Looks inside the MCP text envelope ([{"type": "text", "text": "..."}])
    without stripping it, since the model has always seen tool results in
    that shape -- only the "rows" array inside a "columns"+"rows" JSON
    payload is capped. Anything else (scalars, errors, short listings,
    content that doesn't parse as JSON) passes through completely
    unchanged. Never raises: any parse failure returns the original content.

    This only shortens what re-enters the LLM's context. The full,
    uncompressed result is unaffected -- it's already logged via
    _log_tool_use's `result` field before this function is ever called.
    """
    try:
        outer = json.loads(content)
    except Exception:
        return content

    def _cap_payload(payload_str: str) -> Optional[str]:
        try:
            payload = json.loads(payload_str)
        except Exception:
            return None
        if not (isinstance(payload, dict) and isinstance(payload.get("rows"), list)
                and isinstance(payload.get("columns"), list)):
            return None
        rows = payload["rows"]
        if len(rows) <= max_rows:
            return None
        capped = dict(payload)
        capped["rows"] = rows[:max_rows]
        capped["_truncated"] = {"shown": max_rows, "total": len(rows)}
        return json.dumps(capped)

    if isinstance(outer, list) and len(outer) == 1 and isinstance(outer[0], dict) and "text" in outer[0]:
        capped_text = _cap_payload(outer[0]["text"])
        if capped_text is None:
            return content
        return json.dumps([dict(outer[0], text=capped_text)])

    if isinstance(outer, dict):
        capped = _cap_payload(content)
        return capped if capped is not None else content

    return content


# One hash field per workaround for model misbehavior, incremented each time it
# fires, plus "tool_turns" as the denominator. A workaround still at zero after
# real traffic against the deployed model is a candidate for deletion.
WORKAROUND_COUNTS_KEY = INDEX_NAMESPACE + "workaround_counts"


async def _count_workaround(redis_client, name: str) -> None:
    try:
        await redis_client.hincrby(WORKAROUND_COUNTS_KEY, name, 1)
    except Exception:
        pass  # a missed count must never fail the turn


# Events the audit trail can't see, one hash field per day and name
# ("2026-11-25|direct:browser:sql_query"), so the librarian report can sum the
# days inside its window: calls through doors that skip the request stream,
# and Forget clicks on cached replies.
OPS_COUNTS_KEY = INDEX_NAMESPACE + "ops_counts"


async def count_op(redis_client, name: str) -> None:
    try:
        await redis_client.hincrby(OPS_COUNTS_KEY, f"{time.strftime('%Y-%m-%d', time.gmtime())}|{name}", 1)
    except Exception:
        pass  # a missed count must never fail the call it counts


async def _handle_malformed_retry(
    llm: ChatOpenAI,
    ai_msg: AIMessage,
    messages: list[BaseMessage],
    tool_map: dict,
    malformed_retry_count: int,
) -> tuple[bool, Optional[str], int]:
    """Handle pseudo-JSON emitted in text content instead of native tool calls."""
    if not (isinstance(ai_msg.content, str) and _TOOL_CALL_JSON_KEY_RE.search(ai_msg.content)):
        return False, None, 0

    messages.append(ai_msg)
    if malformed_retry_count >= TOOL_CALL_MALFORMED_RETRY_LIMIT:
        if TOOL_CALL_STDOUT_LOG:
            print("[tool call] Malformed tool-call text limit reached — forcing final answer", flush=True)
        content, tokens = await _force_final_answer(
            llm, messages, tool_map,
            nudge="Don't lie. If no earlier result actually answers the question, say so briefly.",
        )
        return True, content, tokens

    if TOOL_CALL_STDOUT_LOG:
        print(f"[tool call] Malformed tool-call text detected — retrying ({malformed_retry_count})", flush=True)
    messages.append(HumanMessage(content="Use a real tool call, not JSON in your reply text."))
    return True, None, 0

# --- MAIN ENTRY POINT ---
from graph_control_skills import GraphControlSkills # jul 27

async def _run_tool_chat(
    llm: ChatOpenAI,
    system_prompt: str,
    history: list[BaseMessage],
    redis_client,
    vectorizer: HFTextVectorizer,
    user_id: str,
    session_id: str,
    prompt: str,
    compiled_graph: Optional[Any] = None,  # <-- Add this july 27
    config: Optional[RunnableConfig] = None,  # <-- Add this july 27
    role: str = "user",
    dataset_names: Optional[list[str]] = None,
    allow_high_cardinality: bool = False,
) -> tuple[str, int, list[dict], str]:
    """Bind the DragonflyDB tools and let the model call them until it answers.

    The third return value is `tool_log_refs`: [{"tool", "entry_id", "success"}]
    for every tool call made this turn, in call order -- entry_id is the
    _log_tool_use() toollog: key's uuid suffix, used by app.py's chat node to
    attach "view raw" links to the reply.

    The fourth is the answer path, which the auditor indexes and the librarian
    report groups by: "tool_verbatim", "help_tool", "reset", "rollback" and
    "scope_refusal" for the dispatches ahead of the loop; "tool_loop" when the
    loop produced an answer, "tool_gave_up" when it stopped without one,
    "tool_rounds_exhausted" when it ran out of DFLY_TOOL_MAX_ROUNDS, and
    "confirm_required" or "cardinality_ask" when it stopped to ask the user.

    `role` gates which tools are even bound -- non-"librarian" accounts only
    ever get sql_query, see filter_tools_for_role.

    `allow_high_cardinality` is the user's approval to run a GROUP BY that
    sql_query's cardinality guard refused earlier (see
    run_approved_cardinality_override). Without it, a guard refusal ends the
    turn with a question to the user instead of letting the model retry.

    `dataset_names` is this session's locked-in dataset selection (app.py's
    chat_select_datasets), if any -- used only to validate VERBATIM_MODE's
    explicit tool_name(args) call below (see check_dataset_scope), since that's
    the one path here where the user, not the model, names the table/index
    directly. Absent/empty means no selection exists yet -- unrestricted.
    """
    await _count_workaround(redis_client, "tool_turns")
    # decide on reloading of the mcp server for every tool-based chat engagement (False reuses the tools)
    control = GraphControlSkills(compiled_graph)
    tools = filter_tools_for_role(await _get_dfly_tools(False), role)
    tool_map = {t.name: t for t in tools}
    help_tool = tool_map.get("help")

    # Every tool call this turn makes gets logged via _log_tool_use, which
    # returns an entry id; collected here so the caller (the "chat" graph
    # node) can attach them to the reply as "view raw" links -- see every
    # `return ..., tool_log_refs` below.
    tool_log_refs: list[dict] = []

    # ------------------------------------------------------------------
    # VERBATIM_MODE: the user's message is itself an explicit tool_name(args)
    # call -- execute it directly, no LLM judgment involved. Exists because this
    # model has been observed, repeatedly, narrating a tool call instead of
    # making one ("here's the query you could run...") even when explicitly
    # instructed and even when the call was already spelled out verbatim.
    # ------------------------------------------------------------------
    verbatim_call = parse_verbatim_tool_call(prompt, tool_map)
    if verbatim_call is not None:
        await _count_workaround(redis_client, "verbatim_call")
        scope_error = check_dataset_scope(verbatim_call["name"], verbatim_call.get("args"), dataset_names)
        if scope_error is not None:
            if TOOL_CALL_STDOUT_LOG:
                print(f"[verbatim call] {verbatim_call['name']}(args={verbatim_call['args']}) "
                      f"[out of scope]: {scope_error}", flush=True)
            return scope_error, 0, tool_log_refs, "scope_refusal"
        if verbatim_call["name"] == "redis_command":
            confirm_msg = redis_command_confirmation_message(verbatim_call.get("args"))
            if confirm_msg is not None:
                if TOOL_CALL_STDOUT_LOG:
                    print(f"[verbatim call] redis_command(args={verbatim_call['args']}) "
                          f"[needs confirmation]: {confirm_msg}", flush=True)
                await _log_tool_use(
                    redis_client, vectorizer, user_id, session_id, "redis_command", verbatim_call.get("args"),
                    False, "blocked pending human confirmation", prompt,
                    "User typed an explicit redis_command(args) call.",
                )
                return confirm_msg, 0, tool_log_refs, "confirm_required"
        elif verbatim_call["name"] == "sql_query":
            confirm_msg = sql_query_confirmation_message(verbatim_call.get("args"), role)
            if confirm_msg is not None:
                if TOOL_CALL_STDOUT_LOG:
                    print(f"[verbatim call] sql_query(args={verbatim_call['args']}) "
                          f"[needs confirmation]: {confirm_msg}", flush=True)
                await _log_tool_use(
                    redis_client, vectorizer, user_id, session_id, "sql_query", verbatim_call.get("args"),
                    False, "blocked pending human confirmation", prompt,
                    "User typed an explicit sql_query(args) call.",
                )
                return confirm_msg, 0, tool_log_refs, "confirm_required"
        tool_msg, error = await _execute_and_sanitize_tool(tool_map[verbatim_call["name"]], verbatim_call)
        if TOOL_CALL_STDOUT_LOG:
            status = "error" if error else "ok"
            print(f"[verbatim call] {verbatim_call['name']}(args={verbatim_call['args']}) [{status}]: {tool_msg.content}", flush=True)
        verbatim_shape = None
        if verbatim_call["name"] == "sql_query" and isinstance(verbatim_call.get("args"), dict):
            try:
                verbatim_shape = sql_shape(verbatim_call["args"].get("sql", ""))
            except Exception:
                pass
        entry_id = await _log_tool_use(
            redis_client, vectorizer, user_id, session_id, verbatim_call["name"], verbatim_call["args"],
            error is None, error, prompt, "User typed an explicit tool_name(args) call — executed verbatim.",
            shape=verbatim_shape, result=str(tool_msg.content),
        )
        if entry_id is not None:
            tool_log_refs.append({"tool": verbatim_call["name"], "entry_id": entry_id, "success": error is None})
        if error is None:
            tool_msg.content = compress_tool_result(str(tool_msg.content))
        forced_messages = (
            [SystemMessage(content=system_prompt)]
            + history
            + [
                AIMessage(content="", tool_calls=[{
                    "name": verbatim_call["name"], "args": verbatim_call["args"],
                    "id": verbatim_call["id"], "type": "tool_call",
                }]),
                tool_msg,
                HumanMessage(content="Present the result above briefly. Don't re-describe the call, just the answer."),
            ]
        )
        final_response = await _ainvoke_with_retry(llm, forced_messages)
        content = (
            _truncate_at_special_token(final_response.content)
            if isinstance(final_response.content, str)
            else final_response.content
        )
        tokens = (final_response.usage_metadata or {}).get("total_tokens", 0)
        return content or EMPTY_RESPONSE_PLACEHOLDER, tokens, tool_log_refs, "tool_verbatim"

    # ------------------------------------------------------------------
    # HELP-TRIGGER WORKFLOW DISPATCH: on a frustration/help-style message,
    # pick exactly one GraphControlSkills-backed response — never combine
    # them, and never let the LLM's own tool choice see this turn.
    #   - "reset" / "start over" / "clear" / "wipe"   -> wipe thread clean
    #   - "go back" / "undo" / "rollback" [N steps]    -> roll back N turns
    #   - anything else help-shaped                    -> force-call 'help'
    # ------------------------------------------------------------------
    if _HELP_RE.search(prompt):
        rollback_match = _ROLLBACK_RE.search(prompt)
        if rollback_match:
            steps = int(rollback_match.group("steps") or 1)
            try:
                await control.rollback_n_steps(config, steps_back=steps)
                if TOOL_CALL_STDOUT_LOG:
                    print(f"\n[Session Rollback] Rolled back {steps} step(s) for session {session_id}\n")
            except Exception as e:
                if TOOL_CALL_STDOUT_LOG:
                    print(f"[Session Rollback Error] Could not roll back state: {e}")
            return (
                f"Done — I've rolled our conversation back {steps} step(s). Let's continue from there.",
                0,
                tool_log_refs,
                "rollback",
            )

        if _RESET_RE.search(prompt):
            try:
                await control.reset_session_clean(config)
                if TOOL_CALL_STDOUT_LOG:
                    print(f"\n[Session Reset] Cleared history for session {session_id}\n")
            except Exception as e:
                if TOOL_CALL_STDOUT_LOG:
                    print(f"[Session Reset Error] Could not clear state: {e}")
            return (
                "Done — this session's context has been wiped clean. We're starting fresh.",
                0,
                tool_log_refs,
                "reset",
            )

        # _HELP_RE's vague phrasings ("show me my data", "I need my data") are
        # deliberately kept help-shaped rather than data-shaped -- but they can
        # still coincide with a message a similar-enough prior question already
        # has a confidently-established, correct query for. Forcing 'help'
        # unconditionally here would silently discard that in favor of a
        # generic tool listing, with no fallback check at all (unlike the
        # normal round loop, where tool_choice="required" at least lets the
        # model choose). Only a *confident* match (TOOL_LOG_CONFIDENT_COUNT+)
        # overrides the short-circuit -- a single coincidental hit isn't
        # enough evidence to skip the safety net this dispatch exists for.
        confident_hints = [
            h for h in await _correlated_sql_hints(redis_client, vectorizer, prompt, user_id)
            if h["count"] >= TOOL_LOG_CONFIDENT_COUNT
        ]
        if confident_hints and TOOL_CALL_STDOUT_LOG:
            print(f"[help dispatch] '{prompt}' matched _HELP_RE but has a confident historical "
                  f"query pattern ({confident_hints[0]['count']}x) -- falling through to the tool "
                  f"loop instead of forcing help", flush=True)

        if help_tool is not None and not confident_hints:
            call_id = f"forced_help_{uuid.uuid4()}"

            # 1. Programmatically invoke the tool, bypassing the LLM's own tool choice
            forced_call = {"name": "help", "args": {}, "id": call_id}
            tool_msg, error = await _execute_and_sanitize_tool(help_tool, forced_call)

            # 2. Log tool usage for audit
            entry_id = await _log_tool_use(
                redis_client,
                vectorizer,
                user_id,
                session_id,
                "help",
                {},
                error is None,
                error,
                prompt,
                "Forced help tool due to detected user frustration.",
                result=str(tool_msg.content),
            )
            if entry_id is not None:
                tool_log_refs.append({"tool": "help", "entry_id": entry_id, "success": error is None})
            if error is None:
                tool_msg.content = compress_tool_result(str(tool_msg.content))

            # 3. Construct conversation context with the forced result
            forced_messages = (
                [SystemMessage(content=system_prompt)]
                + history
                + [
                    AIMessage(
                        content="Let me pull up the available tools for you.",
                        tool_calls=[
                            {
                                "name": "help",
                                "args": {},
                                "id": call_id,
                                "type": "tool_call",
                            }
                        ],
                    ),
                    tool_msg,
                    HumanMessage(content="Present the help results above briefly."),
                ]
            )

            # 4. Invoke LLM once with tools UNBOUND to format the final empathetic response
            final_response = await _ainvoke_with_retry(llm, forced_messages)
            content = (
                _truncate_at_special_token(final_response.content)
                if isinstance(final_response.content, str)
                else final_response.content
            )
            tokens = (final_response.usage_metadata or {}).get("total_tokens", 0)

            return content or EMPTY_RESPONSE_PLACEHOLDER, tokens, tool_log_refs, "help_tool"

    # Only force a tool call on the first round -- that's the whole point of tool
    # mode (never just chat when the user asked for data). Forcing tool_choice=
    # "required" on every round left the model structurally unable to ever just
    # answer once it ran out of new actions to take, so instead of stopping it
    # repeated its last call verbatim (the exact loop TOOL_CALL_DUPLICATE_LIMIT
    # exists to paper over). Rounds 2+ use "auto" so it can choose to stop.
    llm_required = llm.bind_tools(tools, tool_choice="required", temperature=LLM_TEMPERATURE_TOOLS)
    llm_auto = llm.bind_tools(tools, temperature=LLM_TEMPERATURE_TOOLS)

    original_system_prompt = system_prompt
    if dataset_names:
        system_prompt += (
            f"\nThis session may only use these tables: {', '.join(dataset_names)}. "
            "Never offer, list, or query any other table."
        )
    messages: list[BaseMessage] = [SystemMessage(content=system_prompt)] + history
    total_tokens = 0
    hints_applied = False
    tool_call_count = 0
    seen_indexes: set[str] = set()
    rescue_applied = False
    malformed_retry_count = 0
    last_call_signature = None
    last_call_error: Optional[str] = None
    last_sql_attempt: Optional[str] = None
    duplicate_streak = 0
    consecutive_failures = 0
    forced_round_retries = 0
    relevance_terms = _extract_distinctive_terms(prompt)
    relevance_nudge_given = False
    last_call_relevant = True

    # Blueprint lookup, before round 1 ever runs: if a similar prior prompt
    # was answered successfully with sql_query and that query's shape still
    # correlates with live index metadata, show it as a starting pattern.
    # Sets hints_applied so the post-failure hint search below doesn't
    # re-fetch and re-show the exact same hits after a failure.
    proactive_hints = await _correlated_sql_hints(redis_client, vectorizer, prompt, user_id)
    if proactive_hints:
        hints_applied = True
        hint_message = _sql_hint_message(proactive_hints, after_failure=False)
        if TOOL_CALL_STDOUT_LOG:
            print(f"[proactive hint] injecting {len(proactive_hints)} correlated shape(s) before round 1:\n{hint_message}", flush=True)
        messages.append(HumanMessage(content=hint_message))

    round_num = 0
    max_rounds = DFLY_TOOL_MAX_ROUNDS

    while round_num < max_rounds:
        round_num += 1
        llm_with_tools = llm_required if round_num == 1 else llm_auto
        ai_msg = await _ainvoke_with_retry(llm_with_tools, messages)
        total_tokens += (ai_msg.usage_metadata or {}).get("total_tokens", 0)

        if isinstance(ai_msg.content, str):
            ai_msg.content = _truncate_at_special_token(ai_msg.content)

        tool_calls = ai_msg.tool_calls
        if TOOL_CALL_STDOUT_LOG:
            print(f"\n\ntool_calls == {tool_calls}\nAI_MSG.content = {ai_msg.content}\n******** Prompt: ********** \n{prompt}\n\n")

        if not tool_calls:
            fallback = _parse_fallback_tool_call(ai_msg.content, tool_map)
            if fallback is None:
                # Check for malformed pseudo-JSON in prose
                malformed_retry_count += 1
                should_retry, content, tokens = await _handle_malformed_retry(
                    llm, ai_msg, messages, tool_map, malformed_retry_count
                )
                if should_retry:
                    await _count_workaround(redis_client, "malformed_tool_text")
                    if content is not None:
                        return content, total_tokens + tokens, tool_log_refs, "tool_loop"
                    continue

                if isinstance(ai_msg.content, str) and ai_msg.content:
                    translated = translate_json_tool_calls_to_verbatim(ai_msg.content, tool_map)
                    if translated != ai_msg.content:
                        await _count_workaround(redis_client, "json_to_verbatim")
                        if TOOL_CALL_STDOUT_LOG:
                            print("[tool call] Translated a JSON tool-call example into runnable VERBATIM_MODE syntax", flush=True)
                        return translated, total_tokens, tool_log_refs, "tool_gave_up"

                if is_deflection(ai_msg.content):
                    await _count_workaround(redis_client, "deflection")
                    if TOOL_CALL_STDOUT_LOG:
                        print("[tool call] Model deflected instead of using a tool — replacing with tool listing", flush=True)
                    return tool_listing_message(tool_map), total_tokens, tool_log_refs, "tool_gave_up"

                # Round 1 binds tool_choice="required" specifically so the model
                # can't answer without consulting real data. If the backend didn't
                # actually enforce that and the model just fabricated a plain-prose
                # answer (not a deflection, not a narrated/malformed call — those
                # are handled above), don't trust it: retry the forced round a
                # couple of times with an explicit nudge before giving up.
                if round_num == 1 and forced_round_retries < TOOL_CALL_FORCED_RETRY_LIMIT:
                    forced_round_retries += 1
                    await _count_workaround(redis_client, "forced_round_retry")
                    round_num -= 1
                    messages.append(HumanMessage(
                        content="You must call one of the available tools to answer this — don't answer from memory."
                    ))
                    if TOOL_CALL_STDOUT_LOG:
                        print(
                            f"[forced round] Model ignored tool_choice=required and answered directly "
                            f"— retrying ({forced_round_retries}/{TOOL_CALL_FORCED_RETRY_LIMIT})",
                            flush=True,
                        )
                    continue

                if TOOL_CALL_STDOUT_LOG:
                    print(f"\naimesages: {messages}\n[tool call sequence] completed — --", flush=True)
                final_content = ai_msg.content or EMPTY_RESPONSE_PLACEHOLDER
                if relevance_nudge_given and not last_call_relevant and isinstance(final_content, str):
                    final_content = _append_relevance_caveat(final_content, relevance_terms)
                return final_content, total_tokens, tool_log_refs, "tool_loop"
            tool_calls = [fallback]

        messages.append(ai_msg)
        think, reasoning = _split_think_block(ai_msg.content) if isinstance(ai_msg.content, str) else (None, "")
        duplicate_limit_hit = False
        duplicate_was_failure = False
        failure_limit_hit = False
        # Corrections and hints for this round's calls wait until every call
        # has its ToolMessage: OpenAI rejects a request where anything sits
        # between an assistant's tool_calls and their responses.
        followups: list[HumanMessage] = []

        for call in tool_calls:
            # Guarantee we extract a string name regardless of fallback dict format
            call_name = call.get("name") or call.get("tool") or ""
            if isinstance(call.get("function"), dict):
                call_name = call["function"].get("name", call_name)

            # Ensure call dict has "name" populated for downstream checks
            call["name"] = call_name

            if TOOL_CALL_STDOUT_LOG:
                print(f"[tool call] {call_name}(args={call.get('args')})", flush=True)

            if call_name == "redis_command":
                confirm_msg = redis_command_confirmation_message(call.get("args"))
                if confirm_msg is not None:
                    if TOOL_CALL_STDOUT_LOG:
                        print(f"[tool call] redis_command(args={call.get('args')}) "
                              f"[needs confirmation]: {confirm_msg}", flush=True)
                    await _log_tool_use(
                        redis_client, vectorizer, user_id, session_id, "redis_command", call.get("args"),
                        False, "blocked pending human confirmation", prompt, reasoning,
                    )
                    return confirm_msg, total_tokens, tool_log_refs, "confirm_required"
            elif call_name == "sql_query":
                confirm_msg = sql_query_confirmation_message(call.get("args"), role)
                if confirm_msg is not None:
                    if TOOL_CALL_STDOUT_LOG:
                        print(f"[tool call] sql_query(args={call.get('args')}) "
                              f"[needs confirmation]: {confirm_msg}", flush=True)
                    await _log_tool_use(
                        redis_client, vectorizer, user_id, session_id, "sql_query", call.get("args"),
                        False, "blocked pending human confirmation", prompt, reasoning,
                    )
                    return confirm_msg, total_tokens, tool_log_refs, "confirm_required"

            # Same tool + same args as the last call, N times in a row -> the result
            # won't change; skip re-executing it instead of burning a round repeating
            # it verbatim (the loop that used to run until DFLY_TOOL_MAX_ROUNDS).
            call_signature = (call_name, json.dumps(call.get("args") or {}, sort_keys=True, default=str))
            if call_signature == last_call_signature:
                duplicate_streak += 1
            else:
                duplicate_streak = 1
                last_call_signature = call_signature

            if duplicate_streak > TOOL_CALL_DUPLICATE_LIMIT:
                duplicate_limit_hit = True
                duplicate_was_failure = last_call_error is not None
                if TOOL_CALL_STDOUT_LOG:
                    print(f"[duplicate call] {call_name} repeated {duplicate_streak}x with identical args — skipping", flush=True)
                messages.append(ToolMessage(
                    content="Skipped — identical to a call already made; the result won't change.",
                    tool_call_id=call.get("id", f"skip_{uuid.uuid4()}"),
                ))
                continue

            tool_call_count += 1

            call_index = call["args"].get("index") if isinstance(call.get("args"), dict) else None
            if isinstance(call_index, str) and call_index:
                seen_indexes.add(call_index)

            # 1. Execute Tool and get Output:
            tool_msg, error = await _execute_scoped_tool(
                tool_map.get(call["name"]), call, dataset_names, allow_high_cardinality,
            )

            if TOOL_CALL_STDOUT_LOG:
                status = "error" if error else "ok"
                print(f"[tool result] {call['name']} [{status}]: {tool_msg.content}", flush=True)

            call_sql = call["args"].get("sql") if call["name"] == "sql_query" and isinstance(call.get("args"), dict) else None
            call_shape = None
            if call_sql:
                try:
                    call_shape = sql_shape(call_sql)
                except Exception:
                    pass  # malformed SQL won't parse into a shape -- log without one

            entry_id = await _log_tool_use(
                redis_client, vectorizer, user_id, session_id, call["name"], call["args"],
                error is None, error, prompt, reasoning, shape=call_shape, result=str(tool_msg.content),
                think=think,
            )
            if entry_id is not None:
                tool_log_refs.append({"tool": call["name"], "entry_id": entry_id, "success": error is None})
            override_question = cardinality_override_question(error) if error else None
            if override_question:
                await redis_client.set(
                    _cardinality_override_key(user_id, session_id),
                    json.dumps({"prompt": prompt, "system_prompt": original_system_prompt}),
                    ex=CARDINALITY_OVERRIDE_TTL_SECONDS,
                )
                return override_question, total_tokens, tool_log_refs, "cardinality_ask"
            if error is None:
                # Compress only success bodies -- an error is the correction
                # signal the failure-streak logic below and
                # _required_args_hint depend on, and must stay uncompressed.
                # The uncompressed result was already logged above.
                tool_msg.content = compress_tool_result(str(tool_msg.content))
            messages.append(tool_msg)
            last_call_error = error

            if error is not None:
                if call_sql:
                    last_sql_attempt = call_sql
                consecutive_failures += 1
                if consecutive_failures > TOOL_CALL_FAILURE_RETRY_LIMIT:
                    failure_limit_hit = True
                    if TOOL_CALL_STDOUT_LOG:
                        print(f"[tool failure] {consecutive_failures} consecutive failures — giving up honestly", flush=True)
                else:
                    # Give the model a concrete, schema-grounded correction so its
                    # next attempt actually varies instead of repeating the same
                    # mistake (e.g. a wrong argument name) verbatim.
                    followups.append(HumanMessage(
                        content=f"'{call_name}' failed: {error}\n{_required_args_hint(call_name, tool_map)} "
                                "Fix the arguments and try again."
                    ))
                # 2. Apply Failure Hints (once per turn -- a separate, additional
                # signal from prior successful calls to similar prompts)
                if not hints_applied:
                    hints_applied = True
                    hints = await _find_similar_tool_use(redis_client, vectorizer, prompt, user_id)
                    sql_hints = await _correlate_sql_hits(redis_client, hints)
                    if sql_hints:
                        followups.append(HumanMessage(content=_sql_hint_message(sql_hints, after_failure=True)))
                    else:
                        non_sql_hints = [h for h in hints if h["tool"] != "sql_query"]
                        if non_sql_hints:
                            hint_lines = "\n".join(f"- {h['tool']}(args={h['args']})" for h in non_sql_hints)
                            followups.append(HumanMessage(
                                content="A previous tool call failed. Prior successful patterns:\n" + hint_lines
                            ))
            else:
                consecutive_failures = 0
                last_call_relevant = _looks_relevant(
                    relevance_terms,
                    json.dumps(call.get("args") or {}, default=str),
                    str(tool_msg.content),
                )
                if not last_call_relevant and not relevance_nudge_given:
                    relevance_nudge_given = True
                    await _count_workaround(redis_client, "relevance_nudge")
                    if TOOL_CALL_STDOUT_LOG:
                        print(f"[relevance] '{call_name}' succeeded but matched none of {relevance_terms} — nudging", flush=True)
                    followups.append(HumanMessage(content=_relevance_nudge(relevance_terms)))

        messages.extend(followups)

        # Repeated failures -- whether identical (duplicate_was_failure) or varying
        # attempts that each still failed (failure_limit_hit) -- must never be
        # handed to the LLM to "answer with what you already have": there is no
        # real answer, and that's exactly the prompt that previously led the model
        # to fabricate one from an unrelated tool result. Give up honestly instead.
        if failure_limit_hit or (duplicate_limit_hit and duplicate_was_failure):
            # Before giving up with the generic message, check whether the
            # repeated failures trace back to a table/column that doesn't
            # correlate with live index metadata -- if so, the honest answer
            # isn't "I couldn't do this," it's a concrete question back to
            # the user about which table/column they actually mean. If the
            # table/columns DO resolve, the failures were caused by something
            # else (bad WHERE syntax, an unsupported LIKE pattern, ...) and
            # asking "which table?" would be a non-sequitur -- keep the
            # generic message in that case.
            if last_sql_attempt:
                try:
                    last_shape = sql_shape(last_sql_attempt)
                    resolution = await resolve_shape(redis_client, last_shape)
                except Exception:
                    resolution = {"ok": True}  # couldn't check -- don't invent a claim either way
                if not resolution.get("ok"):
                    candidates = resolution.get("candidates") or []
                    if candidates:
                        ask = (f"I couldn't match this to a table that has all of "
                               f"{resolution['columns']} — did you mean one of: {', '.join(candidates)}?")
                    else:
                        tables = ", ".join(resolution.get("live_tables") or [])
                        ask = (f"I couldn't find a table with a column like {resolution['columns']} — "
                               f"which table should I look in? Available tables: {tables}")
                    return ask, total_tokens, tool_log_refs, "tool_gave_up"
            return _tool_call_failure_message(tool_map), total_tokens, tool_log_refs, "tool_gave_up"

        if duplicate_limit_hit:
            content, tokens = await _force_final_answer(
                llm, messages, tool_map,
                nudge=(
                    f"You've called '{last_call_signature[0]}' with the same arguments "
                    "repeatedly. Stop calling tools and answer now with what you already have."
                ),
            )
            if relevance_nudge_given and not last_call_relevant and isinstance(content, str):
                content = _append_relevance_caveat(content, relevance_terms)
            return content, total_tokens + tokens, tool_log_refs, "tool_loop"

        # 3. Handle Stalls (Too many tool calls without an answer)
        if not rescue_applied and tool_call_count >= TOOL_CALL_RESCUE_THRESHOLD and help_tool and seen_indexes:
            rescue_applied = True
            messages.append(HumanMessage(
                content="You've made several tool calls. Answer now with what you already have."
            ))
            max_rounds += TOOL_CALL_RESCUE_BONUS_ROUNDS

    return _tool_call_failure_message(tool_map), total_tokens, tool_log_refs, "tool_rounds_exhausted"

def _user_ns(user_id: str) -> tuple[str, ...]:
    return ("user", user_id, "long_term")


def _user_session_ns(user_id: str, session_id: str) -> tuple[str, ...]:
    return ("user", user_id, "session", session_id)


# A session's locked-in dataset selection, as [{"name", ...}] -- written by
# app.py's picker and API route and by inbound_mcp.py's ask tools, read by
# whichever process serves the session. None means not chosen yet.
_SESSION_DATASET_SELECTION_KEY = "_dataset_selection"


async def load_session_datasets(store: BaseStore, user_id: str, session_id: str) -> Optional[list[dict]]:
    try:
        item = await store.aget(_user_session_ns(user_id, session_id), _SESSION_DATASET_SELECTION_KEY)
    except Exception:
        return None
    return item.value.get("datasets") if item and item.value else None


async def save_session_datasets(store: BaseStore, user_id: str, session_id: str, datasets: list[dict]) -> None:
    await store.aput(
        _user_session_ns(user_id, session_id), _SESSION_DATASET_SELECTION_KEY, {"datasets": datasets}, index=False,
    )


def _user_sessions_index_ns(user_id: str) -> tuple[str, ...]:
    """Namespace for session-existence markers only — kept separate from
    _user_ns so unfiltered catch-all memory recall (limit=8, no query) isn't
    diluted by markers that carry no fact/preference text.
    """
    return ("user", user_id, "sessions_index")


# ── Grounding knowledge base ──────────────────────────────────────────────────
# Two kinds of entry share one store: "rule" entries are standing domain
# guidance (always true, always relevant -- tone, policy, how to phrase a
# refusal) and "fact" entries are reference material that only matters when
# the current question touches it. Rules go into the system prompt because
# they don't change turn to turn, which is exactly what makes a prompt cache
# hit possible; facts go into the human turn alongside recalled memories
# because which facts apply depends on what was just asked, and re-searching
# per turn is the whole point. Either kind can be scoped to a session's
# datasets with a "dataset:" domain (_in_dataset_scope).

def _system_knowledge_ns(tier: str) -> tuple[str, ...]:
    """tier is "builtin" (shipped with the product, rewritten only by
    seed_knowledge.py) or "curated" (librarian-added at runtime). Both are
    searched identically -- tier only records provenance and who may write."""
    return ("system", "knowledge", tier)


_static_knowledge_cache: dict[str, list[tuple[str, str]]] = {}


def invalidate_static_knowledge_block() -> None:
    """Drop the cached rules so the next turn re-reads them -- call after any
    "rule" entry is added or removed."""
    _static_knowledge_cache.clear()


async def _load_static_knowledge_rules(store: BaseStore) -> list[tuple[str, str]]:
    """Every rule as (domain, text)."""
    try:
        rules: list[tuple[str, str]] = []
        for tier in ("builtin", "curated"):
            items = await store.asearch(_system_knowledge_ns(tier), filter={"kind": "rule"}, limit=200)
            rules.extend((item.value.get("domain", ""), item.value["text"]) for item in items if item.value.get("text"))
    except Exception:
        return []
    return rules


async def get_static_knowledge_block(store: BaseStore, dataset_names: Optional[list[str]] = None) -> str:
    """The rules block for a session with these selected datasets -- the only
    thing the chat nodes call. Rules are cached; a "dataset:" rule is kept
    only when it is in scope (_in_dataset_scope), so a session never carries
    rules about data it can't touch. The block is the same on every turn of a
    session, so the system prompt still caches."""
    if "rules" not in _static_knowledge_cache:
        _static_knowledge_cache["rules"] = await _load_static_knowledge_rules(store)
    rules = [text for domain, text in _static_knowledge_cache["rules"] if _in_dataset_scope(domain, dataset_names)]
    if not rules:
        return ""
    return "Domain rules:\n" + "\n".join(f"- {r}" for r in rules)


def _in_dataset_scope(domain: str, dataset_names: Optional[list[str]]) -> bool:
    """A rule or fact tagged "dataset:<index name or prefix>" is about one
    dataset (or an idx_takearide_-style family) and only applies to a session
    that selected it. No selection means unrestricted, the same convention as
    dataset routing; entries with any other domain always apply."""
    if not dataset_names or not domain.startswith("dataset:"):
        return True
    prefix = domain[len("dataset:"):]
    return any(name.startswith(prefix) for name in dataset_names)


async def _search_domain_facts(
    store: BaseStore, query: str, limit: int = KNOWLEDGE_FACT_LIMIT,
    dataset_names: Optional[list[str]] = None,
) -> list[dict]:
    if not query or not query.strip():
        return []
    # pool > limit for the same reason _batch_search_ops's own pool_size is:
    # store.asearch's FT.HYBRID path narrows its candidate pool to
    # limit + offset via hybrid_keep BEFORE op.filter ever runs, so asking
    # for limit=3 with filter={"kind": "fact"} comes back empty whenever
    # three "rule" entries outrank the facts in the raw hybrid ranking.
    # Over-fetch here, then apply the score floor and truncate ourselves.
    pool = max(limit * 5, 20)
    try:
        results = []
        for tier in ("builtin", "curated"):
            hits = await store.asearch(_system_knowledge_ns(tier), query=query, filter={"kind": "fact"}, limit=pool)
            results.extend(hits)
    except Exception:
        return []
    kept = [
        item for item in results
        if item.score >= KNOWLEDGE_MIN_SCORE and _in_dataset_scope(item.value.get("domain", ""), dataset_names)
    ]
    kept.sort(key=lambda item: item.score, reverse=True)
    return [
        {"title": item.value.get("title", ""), "text": item.value.get("text", ""), "domain": item.value.get("domain", "")}
        for item in kept[:limit]
    ]


# The memories block used to live in the system prompt, but memories are
# fetched fresh every turn -- putting them there meant the system prompt's
# text changed on every turn too, which defeats prompt caching. The system
# prompt is now stable per deployment for a given tool-mode/wizard-state
# combination; _ground_user_turn lives here and is imported by app.py so the
# CLI and the web app can't drift the way BASE_SYSTEM_PROMPT once did (see
# its trailing comment above).
def _ground_user_turn(
    history: list[BaseMessage], memories: list[str], knowledge: list[dict],
) -> list[BaseMessage]:
    if not memories and not knowledge:
        return history
    last_idx = None
    for i in range(len(history) - 1, -1, -1):
        if isinstance(history[i], HumanMessage):
            last_idx = i
            break
    if last_idx is None:
        return history
    last = history[last_idx]
    if not isinstance(last.content, str):
        return history

    blocks = []
    if memories:
        blocks.append("Relevant context from past sessions:\n" + "\n".join(f"- {m}" for m in memories))
    if knowledge:
        # Labeled as system-retrieved: unlabeled, the model read these facts
        # as part of the user's message and told the user "you shared ...".
        blocks.append(
            "Reference notes retrieved by the system, not written by the user "
            "(use only if relevant to the message below):\n"
            + "\n".join(f"- {k['title']}: {k['text']}" for k in knowledge)
        )
    if blocks:
        blocks.append("User message:")
    blocks.append(last.content)

    result = list(history)
    result[last_idx] = HumanMessage(content="\n\n".join(blocks))
    return result


_EDIT_PATTERNS = (
    "actually,",
    "that's not right",
    "that's wrong",
    "that's incorrect",
    "you're wrong",
    "let me correct",
    "to clarify,",
    "actually i ",
    "actually my ",
    "i prefer ",
    "my preference is",
    "please remember that",
    "please note that",
    "forget that",
    "i should clarify",
    "to be clear,",
    "please update that",
    "please correct that",
    "wtf",
    "bull",
    "huh",
    "no",
    "not true",
    "try again", # not sure about try again... :) ot
)

SESSION_EDIT_PROMPT = (
    "The user is correcting or stating a preference/fact about themselves. "
    "Extract the corrected fact or preference as a single clear statement. "
    "Return ONLY valid JSON:\n"
    '{"text": "the fact or preference"}'
)


def _is_catchall(query: str) -> bool:
    q = query.lower()
    return any(p in q for p in _CATCHALL_PATTERNS)


def _is_edit_intent(query: str) -> bool:
    q = query.lower()
    return any(p in q for p in _EDIT_PATTERNS)


def _estimate_tokens(text: str) -> int:
    return len(text) // 4


def _chunk_messages(messages: list[BaseMessage], budget: int = EXTRACTION_CHUNK_BUDGET) -> list[list[BaseMessage]]:
    chunks: list[list[BaseMessage]] = []
    chunk: list[BaseMessage] = []
    count = 0
    for msg in messages:
        t = _estimate_tokens(msg.content)
        if count + t > budget and chunk:
            chunks.append(chunk)
            chunk, count = [], 0
        chunk.append(msg)
        count += t
    if chunk:
        chunks.append(chunk)
    return chunks

def _compress_prompt_messages(messages: list[BaseMessage]) -> list[BaseMessage]:
    """Enforce per-turn size limits before sending history to the LLM.

    - Each AI message is truncated to PROMPT_AI_TOKEN_LIMIT tokens (char estimate).
    - Oldest human turns are dropped (along with their paired AI reply) until the
      total human-message character count fits within PROMPT_HUMAN_CHAR_LIMIT.
      If the newest human message alone exceeds the limit, it is trimmed from the start.
    """
    ai_char_limit = PROMPT_AI_TOKEN_LIMIT * 4

    # Pass 1: cap each AI message
    result: list[BaseMessage] = []
    for msg in messages:
        if isinstance(msg, AIMessage) and len(msg.content) > ai_char_limit:
            result.append(AIMessage(content=msg.content[:ai_char_limit] + "…"))
        else:
            result.append(msg)

    # Pass 2: drop/trim oldest human turns until human total <= PROMPT_HUMAN_CHAR_LIMIT
    human_total = sum(len(m.content) for m in result if isinstance(m, HumanMessage))
    excess = human_total - PROMPT_HUMAN_CHAR_LIMIT
    i = 0
    while i < len(result) and excess > 0:
        if isinstance(result[i], HumanMessage):
            c = len(result[i].content)
            if c <= excess:
                result.pop(i)
                if i < len(result) and isinstance(result[i], AIMessage):
                    result.pop(i)
                excess -= c
            else:
                result[i] = HumanMessage(content=result[i].content[excess:])
                excess = 0
                i += 1
        else:
            i += 1

    return result


# In tool mode, every turn is treated as self-contained (see
# TOOL_MODE_HISTORY_MESSAGES in settings.py): only the most recent message(s)
# are used as context, and the persisted thread is reset every turn so no
# trimmed-out content can ever be implicitly referenced or silently go stale.


async def _reset_via_graph_control(compiled_graph, config) -> None:
    """Wipe the thread clean via GraphControlSkills. Best-effort: if this
    itself fails, swallow it -- a failed wipe here is a lesser problem than
    crashing the turn."""
    try:
        await GraphControlSkills(compiled_graph).reset_session_clean(config)
    except Exception as e:
        if TOOL_CALL_STDOUT_LOG:
            print(f"[stale-context reset] Could not wipe state: {e}", flush=True)


# Deterministic safety net for extraction: EXTRACTION_PROMPT already instructs
# the model to skip data/query results reported by the assistant, but a small
# local model doesn't reliably follow that (confirmed: it still extracted "There
# are 10261 reviews where helpful_1 is greater than 5" as a fact even with the
# instruction in place). Catch what still looks like a query result -- a record
# count, or a raw index name -- rather than a fact the user actually stated.
_TOOL_DATA_RE = re.compile(
    r"""
        \bidx_[a-z0-9_]+\b
        | \bthere \s+ (is|are|were) \s+ \d
        | \b\d[\d,]*\s+(reviews?|records?|results?|rows?|entries|documents?|items?|vehicles?|indexes?)\b
        | \b(count|total|sum|average|avg) \b [^.!?]{0,40} \b (is|was|of) \s+ \d
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _looks_like_tool_data(text: str) -> bool:
    """True if `text` reads like a query/tool result (record counts, raw index
    names) rather than a fact or preference the user stated about themselves.
    """
    return bool(_TOOL_DATA_RE.search(text))


_GROUNDING_PUNCT = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "‛": "'",
    "“": '"', "”": '"', "„": '"',
    "–": "-", "—": "-", "−": "-",
    "…": "...",
})


def _quote_is_grounded(quote: str, source_text: str) -> bool:
    """True only when `quote` really appears in `source_text` -- the
    deterministic check that an extracted fact came from words the user
    actually wrote, rather than from the assistant's turn or from the model's
    own invention.

    Both sides are normalized first (whitespace collapsed, "smart"
    quotes/dashes/ellipsis folded to their plain equivalents, lowercased),
    because a model retyping a quote routinely swaps ' for ’ or reflows the
    spacing without changing a single word -- and a byte-exact comparison would
    throw away a perfectly grounded fact over that. An empty or whitespace-only
    quote is never grounded.
    """
    def norm(text: str) -> str:
        return re.sub(r"\s+", " ", text.translate(_GROUNDING_PUNCT)).strip().lower()

    needle = norm(quote)
    return bool(needle) and needle in norm(source_text)


EXTRACTION_PROMPT = (
    "Given this conversation excerpt, extract facts, user preferences, and notable topics. "
    "Only extract things the USER stated about themselves or their preferences — "
    "e.g. 'my name is Owen', 'I was born on Feb 12th, 1955', 'I prefer dark mode'. "
    "Do NOT extract data, statistics, or query results the assistant reported back "
    "(e.g. record counts, database contents, search results) — that data changes over "
    "time and isn't a fact about the user, no matter how factually stated.\n"
    "For each fact and preference assign a scope:\n"
    "  'user'    — stable info that should persist across all future sessions "
    "(e.g. name, job, location, permanent preferences)\n"
    "  'session' — time-sensitive or context-specific, relevant only to this conversation "
    "(e.g. current news concerns, today's tasks, temporary context)\n"
    "Every fact and preference must also include a \"quote\" field containing the exact "
    "words, copied verbatim, from the USER's own message that it was extracted from. "
    "If you cannot quote the user's own words for it, do not extract it.\n"
    "Return ONLY valid JSON:\n"
    '{"facts": [{"text": "...", "scope": "user|session", "quote": "..."}], '
    '"preferences": [{"text": "...", "scope": "user|session", "quote": "..."}], '
    '"topics": ["..."], "summary": "..."}'
)


# Applied to every async redis-py client this project opens against Dragonfly
# (agent.py, app.py, inbound_mcp.py). Without retry_on_error, a Dragonfly
# restart leaves the connection pool holding sockets that fail with
# "Connection reset by peer" on first use afterward, and that error surfaces
# straight to the chat user instead of the client transparently reconnecting
# and retrying the command. Without socket_timeout/socket_connect_timeout, a
# restart that drops packets instead of resetting the socket hangs the
# request instead of failing fast enough to retry.
#
# semanticcache.py's DragonflySemanticCache and mcp/src/dfly_mcp/client.py use
# the sync redis client instead, which needs its own redis.retry.Retry object
# (the async/sync Retry classes aren't interchangeable) -- both build theirs
# from the same settings.py REDIS_RETRY_*/REDIS_SOCKET_*/REDIS_HEALTH_CHECK_*
# constants as this one, so the numbers stay identical even where the code
# can't be shared directly.
RESILIENT_CONNECTION_ARGS = {
    "protocol": REDIS_PROTOCOL,
    "socket_keepalive": True,
    "socket_timeout": REDIS_SOCKET_TIMEOUT,
    "socket_connect_timeout": REDIS_SOCKET_CONNECT_TIMEOUT,
    "health_check_interval": REDIS_HEALTH_CHECK_INTERVAL,
    "max_connections": REDIS_POOL_MAX_CONNECTIONS,
    "retry_on_error": [RedisConnectionError, RedisTimeoutError],
    "retry": Retry(
        ExponentialBackoff(base=REDIS_RETRY_BACKOFF_BASE, cap=REDIS_RETRY_BACKOFF_CAP),
        retries=REDIS_RETRY_COUNT,
    ),
}


class DragonflyRedisStore(AsyncRedisStore):
    r"""AsyncRedisStore patched for Dragonfly Search compatibility.

    Dragonfly Search doesn't support backslash-escaped dots in TEXT field exact
    queries (e.g. @prefix:user\.long_term) — same class of issue as the
    VECTOR_RANGE fix in DragonflySemanticCache.

    Fix: use TAG field for prefix, store raw (unescaped) namespace values
    (e.g. "user.long_term"), and query with TAG syntax @prefix:{user\.long_term}
    — Dragonfly handles the backslash-escaped dot correctly inside TAG braces.
    """

    def __init__(
        self,
        redis_url: Optional[str] = None,
        *,
        redis_client=None,
        index=None,
        connection_args=None,
        ttl=None,
        cluster_mode=None,
        store_prefix: str = STORE_PREFIX,
        vector_prefix: str = STORE_VECTOR_PREFIX,
    ) -> None:
        connection_args = {**RESILIENT_CONNECTION_ARGS, **(connection_args or {})}
        super().__init__(
            redis_url,
            redis_client=redis_client,
            index=index,
            connection_args=connection_args,
            ttl=ttl,
            cluster_mode=cluster_mode,
            store_prefix=store_prefix,
            vector_prefix=vector_prefix,
        )
        # Patch store_index: change prefix field from TEXT → TAG
        self.store_index = AsyncSearchIndex.from_dict(
            {
                "index": {
                    "name": self.store_prefix,
                    "prefix": self.store_prefix + REDIS_KEY_SEPARATOR,
                    "storage_type": "json",
                },
                "fields": [
                    {"name": "prefix", "type": "tag"},
                    {"name": "key", "type": "tag"},
                    {"name": "created_at", "type": "numeric"},
                    {"name": "updated_at", "type": "numeric"},
                    {"name": "ttl_minutes", "type": "numeric"},
                    {"name": "expires_at", "type": "numeric"},
                ],
            },
            redis_client=self._redis,
        )
        # Patch vector_index prefix field if semantic search is enabled
        if self.index_config:
            index_dict = dict(self.index_config)
            vector_schema: dict[str, Any] = {
                "index": {
                    "name": self.vector_prefix,
                    "prefix": self.vector_prefix + REDIS_KEY_SEPARATOR,
                    "storage_type": index_dict.get("vector_storage_type", "json"),
                },
                "fields": [
                    {"name": "prefix", "type": "tag"},
                    {"name": "key", "type": "tag"},
                    {"name": "field_name", "type": "tag"},
                    {"name": "embedding", "type": "vector"},
                    # Denormalized copy of the embedded text, same idea as
                    # `embedding` itself being a derived copy -- FT.HYBRID
                    # requires its SEARCH (text) and VSIM (vector) clauses to
                    # target fields on the SAME index, and the authoritative
                    # text lives on store_index's `value` blob, on a
                    # different index. Keeping the two indexes separate
                    # (rather than merging them) avoids re-deriving the much
                    # larger override surface AsyncRedisStore's other methods
                    # (get/delete paths outside this subclass) assume for a
                    # two-index store.
                    {"name": "text", "type": "text"},
                    {"name": "created_at", "type": "numeric"},
                    {"name": "updated_at", "type": "numeric"},
                    {"name": "ttl_minutes", "type": "numeric"},
                    {"name": "expires_at", "type": "numeric"},
                ],
            }
            for f in vector_schema["fields"]:
                if f["name"] == "embedding":
                    f["attrs"] = {
                        "algorithm": "flat",
                        "datatype": "float32",
                        "dims": self.index_config["dims"],
                        "distance_metric": {
                            "cosine": "COSINE",
                            "inner_product": "IP",
                            "l2": "L2",
                        }[_ensure_string_or_literal(index_dict.get("distance_type", "cosine"))],
                    }
                    if "ann_index_config" in index_dict:
                        f["attrs"].update(index_dict["ann_index_config"])
                    break
            self.vector_index = AsyncSearchIndex.from_dict(vector_schema, redis_client=self._redis)

    def _raw_ns(self, namespace: tuple[str, ...]) -> str:
        """Raw unescaped namespace for storing in documents."""
        return ".".join(namespace)

    def _tag_filter(self, namespace: tuple[str, ...]) -> str:
        """TAG query term for exact namespace match: {escaped_ns}."""
        return f"{{{_namespace_to_text(namespace)}}}"

    async def _aprepare_batch_PUT_queries(
        self,
        put_ops: Sequence[tuple[int, PutOp]],
    ) -> tuple:
        """Prepare PUT queries storing raw (unescaped) namespace in documents."""
        dedupped_ops: dict = {}
        for _, op in put_ops:
            dedupped_ops[(op.namespace, op.key)] = op

        inserts: list[PutOp] = []
        deletes: list[PutOp] = []
        for op in dedupped_ops.values():
            (deletes if op.value is None else inserts).append(op)

        operations: list[RedisDocument] = []
        to_embed: list[tuple[str, str, str, str]] = []

        for op in deletes:
            query = f"@prefix:{self._tag_filter(op.namespace)} @key:{{{_token_escaper.escape(op.key)}}}"
            results = await self.store_index.search(query)
            for doc in results.docs:
                await self._redis.delete(doc.id)

        for op in inserts:
            now = int(datetime.now(timezone.utc).timestamp() * 1_000_000)
            ttl_minutes = expires_at = None
            if op.ttl is not None:
                ttl_minutes = op.ttl
                expires_at = int((datetime.now(timezone.utc) + timedelta(minutes=op.ttl)).timestamp())

            operations.append(RedisDocument(
                prefix=self._raw_ns(op.namespace),   # raw, not escaped
                key=op.key,
                value=op.value,
                created_at=now,
                updated_at=now,
                ttl_minutes=ttl_minutes,
                expires_at=expires_at,
            ))

            if self.index_config and op.index is not False:
                paths = (
                    self.index_config["__tokenized_fields"]
                    if op.index is None
                    else [(ix, tokenize_path(ix)) for ix in op.index]
                )
                for path, tokenized_path in paths:
                    for text in get_text_at_path(op.value, tokenized_path):
                        to_embed.append((self._raw_ns(op.namespace), op.key, path, text))

        embedding_request = ("", to_embed) if to_embed else None
        return operations, embedding_request

    async def _batch_put_ops(self, put_ops: Sequence[tuple[int, PutOp]]) -> None:
        operations, embedding_request = await self._aprepare_batch_PUT_queries(put_ops)

        for _, op in put_ops:
            query = f"@prefix:{self._tag_filter(op.namespace)} @key:{{{_token_escaper.escape(op.key)}}}"
            results = await self.store_index.search(query)
            if self.cluster_mode:
                for doc in results.docs:
                    await self._redis.delete(doc.id)
                if self.index_config:
                    for doc in (await self.vector_index.search(query)).docs:
                        await self._redis.delete(doc.id)
            else:
                pipeline = self._redis.pipeline(transaction=True)
                for doc in results.docs:
                    pipeline.delete(doc.id)
                if self.index_config:
                    for doc in (await self.vector_index.search(query)).docs:
                        pipeline.delete(doc.id)
                if pipeline.command_stack:
                    await pipeline.execute()

        doc_ids: dict[tuple[str, str], str] = {}
        store_docs: list[Any] = []
        store_keys: list[str] = []
        ttl_tracking: dict[str, tuple[list[str], Optional[float]]] = {}

        for _, op in put_ops:
            if op.value is not None:
                doc_id = str(ULID())
                raw_ns = self._raw_ns(op.namespace)
                doc_ids[(raw_ns, op.key)] = doc_id
                if hasattr(op, "ttl") and op.ttl is not None:
                    main_key = f"{self.store_prefix}{REDIS_KEY_SEPARATOR}{doc_id}"
                    ttl_tracking[main_key] = ([], op.ttl)

        for doc in operations:
            doc_id = doc_ids[(doc["prefix"], doc["key"])]
            doc.pop("ttl_minutes", None)
            doc.pop("expires_at", None)
            store_docs.append(doc)
            store_keys.append(f"{self.store_prefix}{REDIS_KEY_SEPARATOR}{doc_id}")

        if store_docs:
            if self.cluster_mode:
                for i, item in enumerate(store_docs):
                    await self.store_index.load([item], keys=[store_keys[i]])
            else:
                await self.store_index.load(store_docs, keys=store_keys)

        if embedding_request and self.embeddings:
            _, text_params = embedding_request
            vectors = await self.embeddings.aembed_documents([t for _, _, _, t in text_params])
            vector_docs: list[dict[str, Any]] = []
            vector_keys: list[str] = []
            for (ns, key, path, text), vector in zip(text_params, vectors):
                doc_id = doc_ids[(ns, key)]
                vector_docs.append({
                    "prefix": ns,
                    "key": key,
                    "field_name": path,
                    "embedding": vector.tolist() if hasattr(vector, "tolist") else vector,
                    "text": text,  # same string the embedding was computed from -- see the `text` field's comment in __init__
                    "created_at": datetime.now(timezone.utc).timestamp(),
                    "updated_at": datetime.now(timezone.utc).timestamp(),
                })
                vk = f"{self.vector_prefix}{REDIS_KEY_SEPARATOR}{doc_id}"
                vector_keys.append(vk)
                mk = f"{self.store_prefix}{REDIS_KEY_SEPARATOR}{doc_id}"
                if mk in ttl_tracking:
                    ttl_tracking[mk][0].append(vk)

            if vector_docs:
                if self.cluster_mode:
                    for i, item in enumerate(vector_docs):
                        await self.vector_index.load([item], keys=[vector_keys[i]])
                else:
                    await self.vector_index.load(vector_docs, keys=vector_keys)

        for mk, (related, ttl_m) in ttl_tracking.items():
            await self._apply_ttl_to_keys(mk, related, ttl_m)

    def _get_batch_GET_ops_queries(self, get_ops):
        ns_groups: dict = defaultdict(list)
        for idx, op in get_ops:
            ns_groups[op.namespace].append((idx, op.key))

        out = []
        for namespace, items in ns_groups.items():
            _, keys = zip(*items)
            # Use Tag filter with raw namespace — generates @prefix:{user\.long_term}
            prefix_filter = Tag("prefix") == self._raw_ns(namespace)
            filter_str = f"({prefix_filter} "
            filter_str += f"{Tag('key') == list(keys)})" if keys else ")"
            out.append((filter_str, [], namespace, items))
        return out

    def _get_batch_search_queries(self, search_ops):
        queries, embedding_requests = [], []
        for idx, op in search_ops:
            conditions = []
            if op.namespace_prefix:
                escaped = _namespace_to_text(op.namespace_prefix)
                conditions.append(f"@prefix:{{{escaped}*}}")   # TAG wildcard inside braces
            if op.query and self.index_config:
                embedding_requests.append((idx, op.query))
            query = " ".join(conditions) if conditions else "*"
            limit = op.limit if op.limit is not None else 10
            offset = op.offset if op.offset is not None else 0
            queries.append((query, [limit, offset], limit, offset))
        return queries, embedding_requests

    async def _batch_search_ops(self, search_ops, results) -> None:
        queries, embedding_requests = self._get_batch_search_queries(search_ops)
        query_vectors: dict = {}
        if embedding_requests and self.embeddings:
            vectors = await self.embeddings.aembed_documents([q for _, q in embedding_requests])
            query_vectors = dict(zip([i for i, _ in embedding_requests], vectors))

        for (idx, op), (query_str, _, limit, offset) in zip(search_ops, queries):
            if op.query and idx in query_vectors:
                vector = query_vectors[idx]
                vec_bytes = np.asarray(vector, dtype=np.float32).tobytes()
                ns_prefix = self._raw_ns(op.namespace_prefix)

                # FT.HYBRID (text + vector) instead of a pure vector KNN, so a
                # memory that shares a literal term with the query (a name, a
                # model number) can surface even when the embedding smears
                # it. LINEAR is weighted toward the vector arm (0.3 text /
                # 0.7 vector): memory recall's primary signal is semantic
                # similarity, with lexical overlap as a secondary rescue, not
                # a co-equal signal -- see hybrid.py for the empirically
                # confirmed ALPHA=text/BETA=vector convention.
                #
                # FT.HYBRID's FILTER doesn't restrict candidates on this
                # Dragonfly build (verified empirically, see hybrid.py's
                # module docstring) -- so namespace scoping, which is what
                # keeps one user's or one session's memories from leaking
                # into another's, is enforced client-side below via
                # ns_prefix. This is a correctness requirement, not a
                # nicety: over-fetch a generous pool, then filter.
                pool_size = max(limit * 5, 20)
                try:
                    candidates = await hybrid_search(
                        self._redis, self.vector_prefix,
                        text=op.query, vector_field="embedding", vector=vec_bytes,
                        fusion=Linear(alpha=0.3, beta=0.7),
                        load_fields=["prefix", "key"],
                        limit=pool_size,
                    )
                except RedisSearchError:
                    # Stale pool connection (ECONNRESET); retry once.
                    await asyncio.sleep(0.1)
                    candidates = await hybrid_search(
                        self._redis, self.vector_prefix,
                        text=op.query, vector_field="embedding", vector=vec_bytes,
                        fusion=Linear(alpha=0.3, beta=0.7),
                        load_fields=["prefix", "key"],
                        limit=pool_size,
                    )

                scoped = hybrid_keep(
                    candidates,
                    where=lambda h: bool(h.fields.get("key")) and h.fields.get("prefix", "").startswith(ns_prefix),
                    limit=limit + offset,
                )

                items = []
                if scoped:
                    # Batch-fetch the matching store_index docs by (prefix,
                    # key) -- the same TAG-query pattern
                    # _get_batch_GET_ops_queries already uses for a plain
                    # GET, rather than splicing the vector doc's own ULID
                    # (which FT.HYBRID doesn't hand back reliably, see
                    # hybrid.py) into a store_prefix key and pipelining
                    # JSON.GET the way the old pure-KNN version did.
                    by_prefix: dict[str, list[str]] = defaultdict(list)
                    score_by_prefix_key: dict[tuple[str, str], float] = {}
                    for hit in scoped:
                        prefix, key = hit.fields["prefix"], hit.fields["key"]
                        by_prefix[prefix].append(key)
                        score_by_prefix_key[(prefix, key)] = hit.score
                    for prefix, keys in by_prefix.items():
                        query = f"(@prefix:{{{_token_escaper.escape(prefix)}}} {Tag('key') == keys})"
                        res = await self.store_index.search(Query(query).paging(0, len(keys)))
                        for doc in res.docs:
                            try:
                                data = json.loads(doc.json)
                            except Exception:
                                continue
                            if op.filter:
                                value = data.get("value", {})
                                if not all(
                                    (value.get(k) in v if isinstance(v, list) else value.get(k) == v)
                                    for k, v in op.filter.items()
                                ):
                                    continue
                            score = score_by_prefix_key.get((data.get("prefix"), data.get("key")), 0.0)
                            items.append(_row_to_search_item(_decode_ns(data["prefix"]), data, score=score))
                    items.sort(key=lambda it: it.score, reverse=True)
                results[idx] = items[offset:offset + limit]

            else:
                res = await self.store_index.search(Query(query_str).paging(offset, limit))
                items = []
                for doc in res.docs:
                    data = json.loads(doc.json)
                    if op.filter:
                        value = data.get("value", {})
                        if not all(
                            (value.get(k) in v if isinstance(v, list) else value.get(k) == v)
                            for k, v in op.filter.items()
                        ):
                            continue
                    items.append(_row_to_search_item(_decode_ns(data["prefix"]), data))
                results[idx] = items

    async def _batch_list_namespaces_ops(self, list_ops, results) -> None:
        for idx, op in list_ops:
            base_query = "*"
            if op.match_conditions:
                conditions = []
                for cond in op.match_conditions:
                    ns_text = _namespace_to_text(cond.path, handle_wildcards=True)
                    if cond.match_type == "prefix":
                        conditions.append(f"@prefix:{{{ns_text}*}}")
                    elif cond.match_type == "suffix":
                        conditions.append(f"@prefix:*{ns_text}")
                if conditions:
                    base_query = " ".join(conditions)

            try:
                raw = await self._redis.execute_command(
                    "FT.AGGREGATE", self.store_prefix,
                    base_query,
                    "LOAD", "1", "prefix",
                    "GROUPBY", "1", "@prefix",
                    "LIMIT", "0", "10000",
                    "DIALECT", "2",
                )
            except Exception:
                results[idx] = []
                continue

            # raw[0] is result count; raw[1:] are rows of alternating field/value pairs
            namespaces: set = set()
            for row in raw[1:]:
                if not isinstance(row, (list, tuple)):
                    continue
                for i in range(0, len(row) - 1, 2):
                    field = row[i]
                    val = row[i + 1]
                    if (field.decode() if isinstance(field, bytes) else field) == "prefix":
                        prefix_str = val.decode() if isinstance(val, bytes) else val
                        ns = tuple(prefix_str.split("."))
                        if op.max_depth is not None:
                            ns = ns[:op.max_depth]
                        namespaces.add(ns)
                        break

            sorted_ns = sorted(namespaces)
            if op.limit or op.offset:
                o = op.offset or 0
                l = op.limit or 10
                sorted_ns = sorted_ns[o:o + l]
            results[idx] = sorted_ns


class HFVectorizerEmbeddings(Embeddings):
    """Adapts redisvl HFTextVectorizer to the LangChain Embeddings interface
    so DragonflyRedisStore can use the same local model as the semantic cache."""

    def __init__(self, vectorizer: HFTextVectorizer) -> None:
        self._v = vectorizer

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._v.embed_many(texts)

    def embed_query(self, text: str) -> list[float]:
        return self._v.embed(text)


class AgentState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]
    memories: list[str]          # retrieved long-term context, injected fresh each turn
    knowledge: list[dict]        # per-turn domain facts, shape from _search_domain_facts
    catchall_scope: Optional[str]  # "session" | "all" | None — set before ainvoke on catchall queries


async def _setup_topk_keys(redis_client) -> None:
    for key in (TOPK_SESSION_KEY, TOPK_USER_KEY):
        if not await redis_client.exists(key):
            try:
                await redis_client.execute_command(
                    "TOPK.RESERVE", key, TOPK_K, TOPK_WIDTH, TOPK_DEPTH, TOPK_DECAY
                )
            except Exception:
                pass
        _initialized_topk_keys.add(key)


async def _ensure_topk_key(redis_client, key: str, ttl: int) -> None:
    if key in _initialized_topk_keys:
        return
    if not await redis_client.exists(key):
        try:
            await redis_client.execute_command(
                "TOPK.RESERVE", key, TOPK_K, TOPK_WIDTH, TOPK_DEPTH, TOPK_DECAY
            )
            await redis_client.expire(key, ttl)
        except Exception:
            pass
    _initialized_topk_keys.add(key)


async def _record_tokens(redis_client, user_id: str, session_id: str, tokens: int) -> None:
    if tokens <= 0:
        return
    now = datetime.now(timezone.utc)
    day_str   = now.strftime("%Y%m%d")
    month_str = now.strftime("%Y%m")
    year_str  = now.strftime("%Y")
    session_entry = f"{user_id}:{session_id}"

    time_keys = [
        (f"topk:tokens:session:day:{day_str}",    session_entry, TOPK_DAY_TTL),
        (f"topk:tokens:user:day:{day_str}",        user_id,       TOPK_DAY_TTL),
        (f"topk:tokens:session:month:{month_str}", session_entry, TOPK_MONTH_TTL),
        (f"topk:tokens:user:month:{month_str}",   user_id,       TOPK_MONTH_TTL),
        (f"topk:tokens:session:year:{year_str}",  session_entry, TOPK_YEAR_TTL),
        (f"topk:tokens:user:year:{year_str}",     user_id,       TOPK_YEAR_TTL),
    ]
    for key, _, ttl in time_keys:
        await _ensure_topk_key(redis_client, key, ttl)

    pipe = redis_client.pipeline(transaction=False)
    for chunk in _topk_incrby_chunks(tokens):
        pipe.execute_command("TOPK.INCRBY", TOPK_SESSION_KEY, session_entry, chunk)
        pipe.execute_command("TOPK.INCRBY", TOPK_USER_KEY, user_id, chunk)
        for key, entry, _ in time_keys:
            pipe.execute_command("TOPK.INCRBY", key, entry, chunk)
    await pipe.execute()


def _topk_incrby_chunks(tokens: int) -> list[int]:
    """Split tokens into increments within TOPK.INCRBY's allowed range of 1-100000."""
    chunks = [TOPK_MAX_INCRBY] * (tokens // TOPK_MAX_INCRBY)
    remainder = tokens % TOPK_MAX_INCRBY
    if remainder:
        chunks.append(remainder)
    return chunks


async def _fetch_memories(
    store: BaseStore,
    ns: tuple,
    session_ns: tuple,
    query: str,
    catchall: bool = False,
) -> tuple[list[tuple[str, str]], int, int]:
    """Search both namespaces session-first, deduplicate by text.

    Returns (items, lt_count, sess_count) where items is a list of (text, key) pairs
    and the counts are pre-dedup sizes for observability logging.
    """
    if catchall:
        lt_results = await store.asearch(ns, limit=20)
        sess_results = await store.asearch(session_ns, limit=20)
    else:
        lt_results = await store.asearch(ns, query=query, limit=3)
        sess_results = await store.asearch(session_ns, query=query, limit=3)
    seen: set[str] = set()
    items: list[tuple[str, str]] = []
    for r in [*sess_results, *lt_results]:
        txt = r.value.get("text", "")
        if txt and txt not in seen:
            seen.add(txt)
            items.append((txt, r.key or ""))
    return items, len(lt_results), len(sess_results)


def build_graph(llm: ChatOpenAI, cache: DragonflySemanticCache, user_id: str, session_id: str, redis_client) -> StateGraph:
    ns = _user_ns(user_id)
    session_ns = _user_session_ns(user_id, session_id)

    async def retrieve_memories(state: AgentState, config: RunnableConfig, *, store: BaseStore) -> dict:
        if not state["messages"]:
            return {"memories": [], "knowledge": []}
        query = state["messages"][-1].content
        scope = state.get("catchall_scope")
        # Set by inbound_mcp.py from the session's saved selection; the CLI
        # REPL has no picker and leaves it unset (unrestricted).
        dataset_names = config["configurable"].get("dataset_names")

        if scope == "session":
            results = await store.asearch(session_ns, limit=8)
            knowledge = await _search_domain_facts(store, query, dataset_names=dataset_names)
            return {"memories": [r.value["text"] for r in results if r.value.get("text")], "knowledge": knowledge}

        catchall = scope == "all" or _is_catchall(query)
        items, _lt_count, _ss_count = await _fetch_memories(store, ns, session_ns, query, catchall=catchall)
        knowledge = await _search_domain_facts(store, query, dataset_names=dataset_names)
        return {"memories": [txt for txt, _key in items], "knowledge": knowledge}

    async def chat(state: AgentState, config: RunnableConfig, *, store: BaseStore) -> dict:
        user_msg = state["messages"][-1].content

        override = await run_approved_cardinality_override(
            llm, redis_client, cache._vectorizer, user_id, session_id, user_msg,
            compiled_graph=config["configurable"].get("compiled_graph"), config=config,
            dataset_names=config["configurable"].get("dataset_names"),
        )
        if override:
            content, tokens, tool_log_refs, _path = override
            await _record_tokens(redis_client, user_id, session_id, tokens)
            return {"messages": [AIMessage(content=content, additional_kwargs={
                "path": "cardinality_rerun", "tokens": tokens, "tool_log_refs": tool_log_refs})]}

        if is_system_capability_question(user_msg):
            return {"messages": [AIMessage(content=SYSTEM_CAPABILITY_EXPLANATION,
                                           additional_kwargs={"path": "capability"})]}

        scope = state.get("catchall_scope")

        # Checked before the tool_mode branch (like the capability check above)
        # so it short-circuits regardless of Tool Mode state -- catchall recall
        # questions ("what do you know about me?", with `scope` already
        # resolved to "session"/"all" by the REPL's clarifying prompt) were
        # observed causing the same two failures as this question's web-app
        # equivalent: in tool mode, a large session history triggers the
        # stale-context reset before ever answering; in plain chat, the model
        # ignored memories already injected into its system prompt and
        # answered with a canned refusal instead. retrieve_memories already
        # fetched exactly the right scope into state["memories"] -- format
        # that directly instead of trusting the LLM to relay it faithfully.
        if _is_catchall(user_msg):
            memories = state.get("memories", [])
            if not memories:
                content = (
                    "I don't have anything stored for this session yet." if scope == "session"
                    else "I don't have anything stored about you yet — nothing's been saved to memory so far."
                )
            else:
                scope_label = " for this session" if scope == "session" else " about you"
                content = f"Here's what I have stored{scope_label}:\n\n" + "\n".join(f"- {m}" for m in memories)
            return {"messages": [AIMessage(content=content, additional_kwargs={"path": "memory_recall"})]}

        tool_mode = bool(config["configurable"].get("tool_mode"))
        # Get reference to compiled graph passed via configurable
        compiled_graph = config["configurable"].get("compiled_graph")

        # Resolve cache scope and TTL based on clarified intent.
        if scope == "session":
            cache_session_id = session_id
            cache_ttl = CATCHALL_CACHE_SESSION_TTL
        elif scope == "all":
            cache_session_id = None
            cache_ttl = CATCHALL_CACHE_ALL_TTL
        else:
            cache_session_id = session_id
            cache_ttl = None

        # Tool-mode responses depend on live DB state, so bypass the semantic cache.
        hits = None if tool_mode else cache.check(
            prompt=user_msg,
            user_id=user_id,
            session_id=cache_session_id,
        )
        if hits:
            hit_cache = {"status": "hit"}
            if hits[0].get("vector_distance") is not None:
                hit_cache["distance"] = float(hits[0]["vector_distance"])
            return {"messages": [AIMessage(content=hits[0]["response"],
                                           additional_kwargs={"path": "cache_hit", "cache": hit_cache})]}

        system_parts = [BASE_SYSTEM_PROMPT]
        static_knowledge = await get_static_knowledge_block(store, config["configurable"].get("dataset_names"))
        if static_knowledge:
            system_parts.append("\n" + static_knowledge)
        if tool_mode:
            system_parts.append(DFLY_TOOL_SYSTEM_NOTE)
        if scope == "session":
            system_parts.append(
                "\nThe user wants a summary of this conversation only. "
                "Summarize the key topics, facts shared, and any preferences expressed so far in this session."
            )
            if state.get("memories"):
                system_parts.append(
                    "\nFacts and preferences explicitly noted this session:\n"
                    + "\n".join(f"- {m}" for m in state["memories"])
                )
        elif scope == "all":
            if state.get("memories"):
                system_parts.append(
                    "\nThe user wants a summary of everything you know about them across all sessions. "
                    "Here are all stored facts and preferences:\n"
                    + "\n".join(f"- {m}" for m in state["memories"])
                )

        original_messages = list(state["messages"])
        if tool_mode:
            history = original_messages[-TOOL_MODE_HISTORY_MESSAGES:] if TOOL_MODE_HISTORY_MESSAGES > 0 else []
            await _reset_via_graph_control(compiled_graph, config)
        else:
            history = _compress_prompt_messages(original_messages)
        history = _ground_user_turn(history, state.get("memories", []), state.get("knowledge", []))

        tool_log_refs: list[dict] = []
        reasoning = None
        path = "chat_llm"
        if tool_mode:
            # role must be threaded through explicitly -- _run_tool_chat's
            # default (role="user") is the *restricted* one, so leaving this
            # out doesn't fail open, it fails a librarian account down to
            # sql_query only. app.py's chat node already fetches this; this
            # entry point never did, silently under-provisioning every
            # librarian who used tool_mode from the CLI (or, now, from
            # inbound_mcp.py's ask(), which compiles through this same node).
            role = await get_user_role(redis_client, user_id)
            content, tokens, tool_log_refs, path = await _run_tool_chat(
                llm, "\n".join(system_parts), history, redis_client, cache._vectorizer,
                user_id, session_id, user_msg,compiled_graph=compiled_graph, # <-- Pass it here
                config=config,                 # <-- Pass config here
                role=role,
                dataset_names=config["configurable"].get("dataset_names"),
            )
            if isinstance(content, str):
                _, content = _split_think_block(content)
        else:
            response = await _ainvoke_with_retry(llm, [SystemMessage(content="\n".join(system_parts))] + history)
            content = _truncate_at_special_token(response.content) if isinstance(response.content, str) else response.content
            if isinstance(content, str):
                reasoning, content = _split_think_block(content)
            content = content or EMPTY_RESPONSE_PLACEHOLDER
            tokens = (response.usage_metadata or {}).get("total_tokens", 0)
            if not tokens:
                tokens = _estimate_tokens(user_msg) + _estimate_tokens(content)

        await _record_tokens(redis_client, user_id, session_id, tokens)
        uses_memory = (not tool_mode and isinstance(content, str)
                       and uses_memories(content, user_msg, state.get("memories", [])))
        if uses_memory:
            path = "chat_memory"
        if not tool_mode and content and not asks_the_user(content) and not uses_memory:
            cache.store(
                prompt=user_msg,
                response=content,
                user_id=user_id,
                session_id=cache_session_id,
                ttl=cache_ttl,
                metadata={"reasoning": reasoning} if reasoning else None,
            )
        extra_kwargs = {"path": path, "tokens": tokens}
        if tool_log_refs:
            extra_kwargs["tool_log_refs"] = tool_log_refs
        return {"messages": [AIMessage(content=content, additional_kwargs=extra_kwargs)]}

    g = StateGraph(AgentState)
    g.add_node("retrieve_memories", retrieve_memories)
    g.add_node("chat", chat)
    g.add_edge(START, "retrieve_memories")
    g.add_edge("retrieve_memories", "chat")
    g.add_edge("chat", END)
    return g


_TOOL_RESULT_EXTRACTION_PLACEHOLDER = "[tool result omitted from extraction]"


def _strip_tool_bulk_for_extraction(messages: list[BaseMessage]) -> list[BaseMessage]:
    """Collapse ToolMessage content to a short placeholder before chunking for
    extraction. _extract_chunk below already excludes ToolMessage/SystemMessage
    content from what it actually sends the LLM (only Human/AI turns matter) --
    but _chunk_messages still counts every message's full length toward its
    token budget. In a tool-mode session, ToolMessage payloads carry entire
    FT.SEARCH/FT.AGGREGATE/sample_data JSON dumps, so that bulk was fragmenting
    a session's real (small) Human/AI content into far more chunks than
    necessary -- each chunk its own concurrent LLM call, all piling up
    serially against vllm-mlx's single execution slot. That's the root cause
    of extraction/summarization taking minutes after a long tool-mode session:
    the chunk count was driven by discarded content, not by what was actually
    being extracted.
    """
    return [
        ToolMessage(content=_TOOL_RESULT_EXTRACTION_PLACEHOLDER, tool_call_id=getattr(m, "tool_call_id", ""))
        if isinstance(m, ToolMessage) else m
        for m in messages
    ]


async def extract_and_store(
    messages: list[BaseMessage],
    store: BaseStore,
    llm: ChatOpenAI,
    session_id: str,
    user_id: str,
    cache: DragonflySemanticCache,
    session_ttl_minutes: int = 1440,
) -> None:
    if len(messages) < 2:
        return
    messages = _strip_tool_bulk_for_extraction(messages)

    ns = _user_ns(user_id)
    session_ns = _user_session_ns(user_id, session_id)

    def _item_scope(item) -> tuple[str, str]:
        """Return (text, scope) from either a {text, scope} dict or a plain string."""
        if isinstance(item, dict):
            scope = item.get("scope", "user")
            return item.get("text", ""), scope if scope in ("user", "session") else "user"
        return str(item), "user"

    def _item_quote(item) -> str:
        """The user's own words this item claims to come from, from a
        {text, scope, quote} dict. A plain-string item (the old shape) has no
        quote and returns "" -- which fails _quote_is_grounded below and gets
        dropped, deliberately: an item with nothing to check against is exactly
        what the grounding filter is for, not a case to wave through."""
        return item.get("quote", "") if isinstance(item, dict) else ""

    async def _extract_chunk(chunk: list[BaseMessage]) -> tuple[list[tuple[str, str, str]], dict]:
        # HumanMessage/AIMessage only -- ToolMessage (raw tool-call results) and
        # SystemMessage (internal prompts/nudges) were previously lumped in as
        # "Assistant: ..." too, which is how live query results and result
        # counts ended up stored as if they were durable facts about the user.
        conv_lines = [
            f"{'User' if isinstance(m, HumanMessage) else 'Assistant'}: {m.content}"
            for m in chunk
            if isinstance(m, (HumanMessage, AIMessage)) and isinstance(m.content, str) and m.content
        ]
        if not conv_lines:
            return [], {}
        conv = "\n".join(conv_lines)
        # The grounding check (below) compares a quote against what the USER
        # actually wrote, so it needs the human turns alone -- `conv` above
        # interleaves "Assistant:" lines, and a quote lifted from those is
        # exactly the extraction this filter exists to reject.
        user_text = "\n".join(
            m.content for m in chunk
            if isinstance(m, HumanMessage) and isinstance(m.content, str) and m.content
        )
        try:
            resp = await llm.ainvoke([
                SystemMessage(content=EXTRACTION_PROMPT),
                HumanMessage(content=conv),
            ])
        except Exception:
            return [], {}
        content = _truncate_at_special_token(resp.content) if isinstance(resp.content, str) else resp.content
        if isinstance(content, str):
            _, content = _split_think_block(content)
        data = _parse_json_object(content)
        if data is None:
            return [], {}

        # Filter data["facts"]/["preferences"] in place, before anything below
        # (or the cache_parts builder in the outer loop, which reads the same
        # `data` dict) consumes them, so both stay consistent.
        for key in ("facts", "preferences"):
            data[key] = [
                item for item in data.get(key, [])
                if not _looks_like_tool_data(_item_scope(item)[0])
                and _quote_is_grounded(_item_quote(item), user_text)
            ]
        if data.get("summary") and _looks_like_tool_data(data["summary"]):
            data["summary"] = None

        ts = str(int(time.time()))
        entries: list[tuple[str, str, str]] = []
        for i, item in enumerate(data.get("facts", [])):
            text, scope = _item_scope(item)
            if text:
                entries.append((f"fact_{ts}_{i}", text, scope))
        for i, item in enumerate(data.get("preferences", [])):
            text, scope = _item_scope(item)
            if text:
                entries.append((f"pref_{ts}_{i}", text, scope))
        if data.get("summary"):
            entries.append((f"summary_{ts}", data["summary"], "user"))
        return entries, data

    chunks = _chunk_messages(messages)
    chunk_results = await asyncio.gather(*[_extract_chunk(c) for c in chunks])

    ts = str(int(time.time()))
    cache_parts: list[str] = []

    for entries, data in chunk_results:
        for key, text, scope in entries:
            target_ns = ns if scope == "user" else session_ns
            existing = await store.asearch(target_ns, query=text, limit=1)
            if existing and existing[0].score >= DEDUP_THRESHOLD:
                continue
            put_kwargs: dict = {"ttl": session_ttl_minutes} if scope == "session" else {}
            await store.aput(
                target_ns,
                f"{session_id}_{key}",
                {"text": text, "session_id": session_id, "ts": ts, "scope": scope},
                **put_kwargs,
            )

        parts = []
        if data.get("facts"):
            parts.append("Facts:\n" + "\n".join(
                f"- {f['text'] if isinstance(f, dict) else f}" for f in data["facts"]
            ))
        if data.get("preferences"):
            parts.append("Preferences:\n" + "\n".join(
                f"- {p['text'] if isinstance(p, dict) else p}" for p in data["preferences"]
            ))
        if data.get("summary"):
            parts.append(f"Summary: {data['summary']}")
        cache_parts.extend(parts)

    if cache_parts:
        cache.refresh_catchall_cache(
            session_id, user_id, "\n\n".join(cache_parts), _CATCHALL_PATTERNS,
            ttl=CATCHALL_CACHE_SESSION_TTL,
        )


async def _extract_and_store_session_edit(
    user_msg: str,
    assistant_reply: str,
    store: BaseStore,
    llm: ChatOpenAI,
    session_id: str,
    user_id: str,
    session_ttl_minutes: int,
) -> None:
    session_ns = _user_session_ns(user_id, session_id)
    try:
        resp = await llm.ainvoke([
            SystemMessage(content=SESSION_EDIT_PROMPT),
            HumanMessage(content=f"User: {user_msg}\nAssistant: {assistant_reply}"),
        ])
    except Exception:
        return
    content = _truncate_at_special_token(resp.content) if isinstance(resp.content, str) else resp.content
    if isinstance(content, str):
        _, content = _split_think_block(content)
    data = _parse_json_object(content)
    text = data.get("text", "").strip() if data else ""
    if not text:
        return
    ts = str(int(time.time()))
    await store.aput(
        session_ns,
        f"edit_{ts}",
        {"text": text, "session_id": session_id, "ts": ts},
        ttl=session_ttl_minutes,
    )


# Every entry point shares one cache index, so they must all declare the same fields.
_CACHE_FILTERABLE_FIELDS = [
    {"name": "user_id", "type": "tag"},
    {"name": "session_id", "type": "tag"},
    {"name": "datasets", "type": "tag"},
    {"name": "shared", "type": "tag"},
]


def build_semantic_cache(vectorizer, redis_url: str, distance_threshold: float, *, overwrite: bool) -> DragonflySemanticCache:
    """The shared semantic cache. overwrite=True drops and recreates its index."""
    return DragonflySemanticCache(
        name=CACHE_INDEX_NAME,
        vectorizer=vectorizer,
        redis_url=redis_url,
        distance_threshold=distance_threshold,
        overwrite=overwrite,
        filterable_fields=_CACHE_FILTERABLE_FIELDS,
    )


def _index_signature(key_type: str, prefixes, fields) -> tuple:
    """What decides whether a live index answers queries the way this build
    expects: storage type, key prefixes, and per field its path, type and, for
    vectors, dimensions, metric and algorithm. Options that never change query
    results (TAG separator, TEXT weight, SORTABLE) are left out."""
    return (key_type.upper(), tuple(sorted(p.rstrip(":") for p in prefixes)), tuple(sorted(fields)))


def _schema_signature(schema) -> tuple:
    storage = schema.index.storage_type.value
    prefix = schema.index.prefix
    fields = []
    for f in schema.fields.values():
        ident = (f.path or f"$.{f.name}") if storage == "json" else f.name
        entry = (f.name, ident, f.type.value.upper())
        if f.type.value == "vector":
            entry += (int(f.attrs.dims), f.attrs.distance_metric.value.upper(), f.attrs.algorithm.value.upper())
        fields.append(entry)
    return _index_signature(storage, [prefix] if isinstance(prefix, str) else prefix, fields)


def _live_signature(info: list) -> tuple:
    def d(v):
        return v.decode() if isinstance(v, bytes) else v

    def pairs(items):  # FT.INFO sections are flat key/value lists
        return {d(k): v for k, v in zip(items[::2], items[1::2])}

    top = pairs(info)
    definition = pairs(top["index_definition"])
    prefixes = definition["prefixes"]
    fields = []
    for attr in top["attributes"]:
        a = {k: d(v) for k, v in pairs(attr).items()}
        entry = (a["attribute"], a["identifier"], a["type"].upper())
        if entry[2] == "VECTOR":
            entry += (int(a["dim"]), a["distance_metric"].upper(), a["algorithm"].upper())
        fields.append(entry)
    return _index_signature(d(definition["key_type"]),
                            [d(p) for p in prefixes] if isinstance(prefixes, list) else [d(prefixes)], fields)


async def ensure_index(redis_client, index) -> str:
    """Make the live index match `index.schema` (a redisvl AsyncSearchIndex).
    A missing index is created. One whose definition differs -- a field added,
    removed or retyped, a new embedding dimension, a library upgrade's new
    schema -- is dropped and recreated with its documents kept, and Dragonfly
    re-indexes them. Returns "created", "current" or "rebuilt"."""
    name = index.schema.index.name
    try:
        info = await redis_client.execute_command("FT.INFO", name)
    except Exception:
        await index.create(overwrite=False)
        return "created"
    if _live_signature(info) == _schema_signature(index.schema):
        return "current"
    await redis_client.execute_command("FT.DROPINDEX", name)
    await index.create(overwrite=False)
    print(f"[startup] search index {name} rebuilt to match this build's schema", flush=True)
    return "rebuilt"


@asynccontextmanager
async def open_memory(redis_url: str, ttl_seconds: int, vectorizer):
    """Yields (checkpointer, store), both set up, with the TopK keys in place."""
    ttl_cfg = {"default_ttl": ttl_seconds // 60, "refresh_on_read": True}  # AsyncRedisSaver expects minutes
    index_cfg = {"embed": HFVectorizerEmbeddings(vectorizer), "dims": EMBEDDING_DIMS, "fields": ["text"]}
    async with AsyncRedisSaver.from_conn_string(
        redis_url,
        connection_args=RESILIENT_CONNECTION_ARGS,
        ttl=ttl_cfg,
        checkpoint_prefix=CHECKPOINT_PREFIX,
        checkpoint_write_prefix=CHECKPOINT_WRITE_PREFIX,
    ) as checkpointer:
        await checkpointer.asetup()
        async with DragonflyRedisStore.from_conn_string(
            redis_url,
            index=index_cfg,
            store_prefix=STORE_PREFIX,
            vector_prefix=STORE_VECTOR_PREFIX,
        ) as store:
            await store.setup()
            # setup() and asetup() create only missing indexes and leave an existing
            # one alone, so a schema change in this build (or a library upgrade)
            # would otherwise never reach a deployment that already has data.
            for index in (checkpointer.checkpoints_index, checkpointer.checkpoint_writes_index,
                          store.store_index, store.vector_index,
                          AsyncSearchIndex(TOOL_LOG_SCHEMA, redis_client=store._redis)):
                await ensure_index(store._redis, index)
            await _setup_topk_keys(store._redis)
            yield checkpointer, store


async def run(args: argparse.Namespace) -> None:
    redis_url = args.uri
    host, port, username, password, use_tls = parse_dragonfly_uri(redis_url)
    session_id = args.session or str(uuid.uuid4())
    user_id = args.user
    config = {"configurable": {"thread_id": session_id, "channel": "cli"}}
    _configure_dfly_mcp(host, port, username, password, use_tls)

    vectorizer = HFTextVectorizer(model=EMBEDDING_MODEL)
    cache = build_semantic_cache(vectorizer, redis_url, args.threshold, overwrite=True)
    # Two ChatOpenAI instances at two temperatures, same convention as
    # settings.py's LLM_TEMPERATURE_CHAT vs LLM_TEMPERATURE_EXTRACTION: chat
    # wants natural variety, extraction wants deterministic JSON. This entry
    # point used to build one instance at the extraction temperature and
    # reuse it for chat too, so the CLI's plain-chat replies ran at 0.0
    # instead of the configured chat temperature -- the web app has always
    # had its own bug in the other direction (one _llm at the chat
    # temperature, reused for extraction). Both are fixed the same way: one
    # object per purpose.
    common_kwargs = build_llm_kwargs()
    llm = ChatOpenAI(temperature=LLM_TEMPERATURE_CHAT, **common_kwargs)
    extraction_llm = ChatOpenAI(temperature=LLM_TEMPERATURE_EXTRACTION, **common_kwargs)

    session_ttl_minutes = max(1, args.ttl // 60)

    async with open_memory(redis_url, args.ttl, vectorizer) as (checkpointer, store):
        compiled = build_graph(llm, cache, user_id, session_id, store._redis).compile(checkpointer=checkpointer, store=store)
        # Store the compiled graph inside config so nodes can access it via RunnableConfig
        config["configurable"]["compiled_graph"] = compiled

        print(f"User    : {user_id}")
        print(f"Session : {session_id}")
        print(f"Dragonfly: {host}:{port} ({'TLS' if use_tls else 'plaintext'})  |  Session TTL: {args.ttl}s")
        print("Type 'END' to quit.\n")

        messages: list[BaseMessage] = []
        turn_count = 0
        pending: list[asyncio.Task] = []

        try:
            while True:
                user_input = input("You> ").strip()
                if not user_input or user_input.lower() == "end":
                    break

                catchall_scope = None
                if _is_catchall(user_input):
                    print(
                        "\nAssistant: Do you want me to reflect on this session alone, "
                        "or on all the discussions we have had? (session/all)"
                    )
                    scope_raw = input("You> ").strip().lower()
                    catchall_scope = "session" if "session" in scope_raw else "all"

                is_tool_trigger = bool(_DFLY_TOOL_TRIGGER_RE.search(user_input))
                is_help_trigger = bool(_HELP_RE.search(user_input))  
                print(f'is_tool_trigger: {is_tool_trigger}   is_help_trigger: {is_help_trigger}')  
                # 1. Enable tool mode if either trigger matches
                tool_mode = is_tool_trigger or is_help_trigger

                # 2. Clean whichever trigger was matched from the user input
                clean_input = user_input
                if is_tool_trigger:
                    clean_input = _DFLY_TOOL_TRIGGER_RE.sub("", clean_input).strip()
                elif is_help_trigger:
                    clean_input = _HELP_RE.sub("", clean_input).strip()
                config["configurable"]["tool_mode"] = tool_mode

                result = await compiled.ainvoke(
                    {"messages": [HumanMessage(content=clean_input)], "memories": [], "knowledge": [], "catchall_scope": catchall_scope},
                    config=config,
                )
                reply = result["messages"][-1].content
                messages += [HumanMessage(content=clean_input), AIMessage(content=reply)]
                turn_count += 1

                print(f"\nAssistant: {reply}\n")

                if _is_edit_intent(user_input):
                    pending.append(asyncio.create_task(
                        _extract_and_store_session_edit(
                            user_input, reply, store, extraction_llm,
                            session_id, user_id, session_ttl_minutes,
                        )
                    ))

                if not args.no_background and turn_count % EXTRACTION_EVERY_N == 0:
                    pending.append(asyncio.create_task(
                        extract_and_store(list(messages), store, extraction_llm, session_id, user_id, cache, session_ttl_minutes)
                    ))
                    print("[Background memory extraction scheduled]")

        except (KeyboardInterrupt, EOFError):
            print("\nExiting...")

        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        print("Extracting session memories...")
        await extract_and_store(messages, store, extraction_llm, session_id, user_id, cache, session_ttl_minutes)
        print("Memories saved.")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="LangGraph agent with two-tier memory on DragonflyDB")
    p.add_argument(
        "-U", "--uri", default=build_redis_url(),
        help="DragonflyDB connection URI, e.g. redis://host:6379 or "
             "rediss://user:pass@host:6385 for TLS (default: %(default)s)",
    )
    p.add_argument("--threshold",      type=float, default=CACHE_DISTANCE_THRESHOLD)
    p.add_argument("--session",        default=None, help="Resume a prior session by ID")
    p.add_argument("--ttl",            type=int, default=SESSION_TTL_SECONDS, help="Session memory TTL in seconds")
    p.add_argument("--user",           default="default", help="Stable user ID for memory namespace isolation")
    p.add_argument("--no-background",  action="store_true", dest="no_background")
    return p.parse_args()


if __name__ == "__main__":
    asyncio.run(run(parse_args()))
