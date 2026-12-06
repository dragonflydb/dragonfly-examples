# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""
Centralized configuration for the DragonflyDB agent project.

Every setting reads from an environment variable first, then falls back to the
hardcoded default below.  Override at runtime with environment variables or by
editing the defaults here — you should never need to touch app.py, agent.py, or
semanticcache.py for connection or tuning changes.

TLS quick-start: app.py/agent.py take a single connection URI (-U/--uri) --
use a rediss:// scheme instead of redis:// to enable TLS, e.g.:
    python app.py -U rediss://host:6385?ssl_cert_reqs=none   # self-signed cert
"""

import os
from urllib.parse import urlsplit

# ── Shared index namespace ────────────────────────────────────────────────────
# Every RediSearch index this app creates (store, store_vectors, checkpoint,
# checkpoint_write, idx_tool_log, llm_semantic_cache) — and the Redis keys each
# one indexes — live under this prefix, so the whole harness's data can be
# scanned/dropped as one unit without touching unrelated keys on the instance.

INDEX_NAMESPACE = os.getenv("INDEX_NAMESPACE", "dflyrissystemharness:")

# ── Dragonfly connection ──────────────────────────────────────────────────────

DRAGONFLY_HOST     = os.getenv("DRAGONFLY_HOST",     "localhost")
DRAGONFLY_PORT     = int(os.getenv("DRAGONFLY_PORT", "7900"))
DRAGONFLY_USERNAME = os.getenv("DRAGONFLY_USERNAME") or None
DRAGONFLY_PASSWORD = os.getenv("DRAGONFLY_PASSWORD") or None

# TLS on/off is decided by the connection URI's scheme (redis:// vs rediss://,
# see parse_dragonfly_uri below), not by an env var. These two only configure
# certificate verification for the dfly-mcp subprocess once TLS is on.
DRAGONFLY_SSL_CA_CERT   = os.getenv("DRAGONFLY_SSL_CA_CERT")   or None  # None → skip CA verification
DRAGONFLY_SSL_CERT_REQS = os.getenv("DRAGONFLY_SSL_CERT_REQS", "none").lower()  # "none" | "required"

# ── Connection pool ───────────────────────────────────────────────────────────
# Every redis client this project opens (agent.py, app.py, inbound_mcp.py,
# semanticcache.py) is built from these same numbers, so a Dragonfly restart
# looks the same to every caller: sockets time out instead of hanging forever,
# and a command that lands on a socket the restart broke gets retried against
# a fresh connection instead of failing the request it was serving.

REDIS_POOL_MAX_CONNECTIONS   = int(os.getenv("REDIS_POOL_MAX_CONNECTIONS",   "50"))
REDIS_SOCKET_TIMEOUT         = float(os.getenv("REDIS_SOCKET_TIMEOUT",       "5.0"))
REDIS_SOCKET_CONNECT_TIMEOUT = float(os.getenv("REDIS_SOCKET_CONNECT_TIMEOUT", "5.0"))
REDIS_HEALTH_CHECK_INTERVAL  = int(os.getenv("REDIS_HEALTH_CHECK_INTERVAL",  "30"))
REDIS_RETRY_COUNT            = int(os.getenv("REDIS_RETRY_COUNT",           "3"))
REDIS_RETRY_BACKOFF_BASE     = float(os.getenv("REDIS_RETRY_BACKOFF_BASE",  "0.1"))
REDIS_RETRY_BACKOFF_CAP      = float(os.getenv("REDIS_RETRY_BACKOFF_CAP",   "2.0"))

# redis-py defaults new connections to RESP3 (HELLO 3). Dragonfly's FT.SEARCH /
# FT.AGGREGATE reply under RESP3 is still the flat RESP2-shaped array, not the
# map reply redis-py's RESP3 search-result parser requires, so any FT.SEARCH
# over a RESP3 connection raises AttributeError: 'list' object has no
# attribute 'items'. Pin RESP2 until Dragonfly emits RESP3 map replies for
# search commands. Not env-overridable -- this is a compatibility
# requirement, not a tuning knob.
REDIS_PROTOCOL = 2

# ── LLM ──────────────────────────────────────────────────────────────────────

LLM_BASE_URL               = os.getenv("LLM_BASE_URL",  "http://localhost:6060/v1")
# the model is picked up from launch.sh if you set it there, this next line will not override it:
LLM_MODEL                  = os.getenv("LLM_MODEL","mlx-community/Qwen3.8-27B-4bit")
#This model only works with its trained data and rejects most session-based requests: LLM_MODEL                  = os.getenv("LLM_MODEL", "mlx-community/MiniCPM5-1B-OptiQ-4bit")
LLM_TEMPERATURE_CHAT       = float(os.getenv("LLM_TEMPERATURE_CHAT",       "0.18"))
LLM_TEMPERATURE_EXTRACTION = float(os.getenv("LLM_TEMPERATURE_EXTRACTION", "0.0"))
LLM_TEMPERATURE_TOOLS      = float(os.getenv("LLM_TEMPERATURE_TOOLS",      "0.0"))  # tool-mode rounds; hosted reasoning models (e.g. gpt-5-nano) accept only 1
TOKEN_LIMIT                = int(os.getenv("TOKEN_LIMIT", "16384"))
# Greedy decoding (LLM_TEMPERATURE_TOOLS=0.0 in tool mode) has no built-in defense against
# getting stuck repeating itself on repetitive input (e.g. summarizing a long
# key:value dump like INFO) -- this is the mitigation. 1.0 = disabled; ~1.1-1.2
# is a mild, safe penalty; much higher can distort legitimate repeated terms
# (index names, field names) in an otherwise-correct answer.
REPETITION_PENALTY         = float(os.getenv("REPETITION_PENALTY", "1.15"))

# A real remote/hosted provider needs a real bearer token; local vllm-mlx never
# checks it, hence the harmless-looking default every ChatOpenAI instance in
# this project used to hardcode as a literal instead of a setting.
LLM_API_KEY = os.getenv("LLM_API_KEY", "not-needed")

# vllm-mlx needs max_tokens and repetition_penalty forced through extra_body
# rather than passed as normal ChatOpenAI kwargs -- see build_llm_kwargs's own
# comment for why. Most hosted/remote OpenAI-compatible providers want the
# opposite: a plain max_tokens kwarg works there, and repetition_penalty isn't a
# standard field most of them accept at all -- sent via extra_body, it risks a
# flat 400 for an unrecognized parameter rather than being silently ignored. On
# by default so this project's own local vllm-mlx setup is unchanged; turn off
# for a different backend.
LLM_EXTRA_BODY_TUNING = os.getenv("LLM_EXTRA_BODY_TUNING", "true").lower() == "true"


def build_llm_kwargs() -> dict:
    """The {base_url, model, api_key, ...} kwargs every ChatOpenAI instance in
    this project is built from -- one place so agent.py, app.py, and
    inbound_mcp.py can't drift from each other on how a different LLM backend
    gets wired in.

    NOT max_tokens=TOKEN_LIMIT as a plain kwarg when LLM_EXTRA_BODY_TUNING is on
    -- this langchain-openai version silently renames it to max_completion_tokens
    in the request body, a field vllm-mlx's server never reads (falling back to
    its own 32768 default instead, silently). Routing it through extra_body sends
    the literal "max_tokens" key vllm-mlx actually reads; repetition_penalty has
    to go through extra_body too, not model_kwargs, or the request fails (neither
    is a standard OpenAI field). LLM_EXTRA_BODY_TUNING=false flips both back to
    ordinary kwargs instead: max_tokens alone, translated to the modern
    max_completion_tokens field most hosted APIs actually expect, with no
    repetition_penalty at all.
    """
    kwargs = {"base_url": LLM_BASE_URL, "model": LLM_MODEL, "api_key": LLM_API_KEY}
    if LLM_EXTRA_BODY_TUNING:
        kwargs["extra_body"] = {"max_tokens": TOKEN_LIMIT, "repetition_penalty": REPETITION_PENALTY}
    else:
        kwargs["max_tokens"] = TOKEN_LIMIT
    return kwargs

# ── Embedding ─────────────────────────────────────────────────────────────────

EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "sentence-transformers/all-mpnet-base-v2")
EMBEDDING_DIMS  = int(os.getenv("EMBEDDING_DIMS", "768"))

# ── Long-term memory (RedisStore) ─────────────────────────────────────────────

STORE_PREFIX        = os.getenv("STORE_PREFIX",        INDEX_NAMESPACE + "store")
STORE_VECTOR_PREFIX = os.getenv("STORE_VECTOR_PREFIX", INDEX_NAMESPACE + "store_vectors")

# ── Checkpointing (RedisSaver) ─────────────────────────────────────────────────

CHECKPOINT_PREFIX       = os.getenv("CHECKPOINT_PREFIX",       INDEX_NAMESPACE + "checkpoint")
CHECKPOINT_WRITE_PREFIX = os.getenv("CHECKPOINT_WRITE_PREFIX", INDEX_NAMESPACE + "checkpoint_write")

# ── Semantic cache ────────────────────────────────────────────────────────────

CACHE_INDEX_NAME           = os.getenv("CACHE_INDEX_NAME",          INDEX_NAMESPACE + "llm_semantic_cache")
CACHE_DISTANCE_THRESHOLD   = float(os.getenv("CACHE_DISTANCE_THRESHOLD", "0.15"))
RESPONSE_CHUNK_SIZE        = int(os.getenv("RESPONSE_CHUNK_SIZE",   "3000"))
CATCHALL_CACHE_SESSION_TTL = int(os.getenv("CATCHALL_CACHE_SESSION_TTL", "600"))   # 10 min
CATCHALL_CACHE_ALL_TTL     = int(os.getenv("CATCHALL_CACHE_ALL_TTL",     "1800"))  # 30 min

# ── Session / web server ──────────────────────────────────────────────────────

SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_SECONDS", str(86400 * 365 * 7)))  # 7 years
WEB_PORT            = int(os.getenv("WEB_PORT", "8080"))

# ── Memory extraction ─────────────────────────────────────────────────────────

EXTRACTION_EVERY_N      = int(os.getenv("EXTRACTION_EVERY_N",      "5"))
# Raised 25% (7000 -> 8750): fewer, larger chunks means fewer separate LLM
# calls per extraction run. That matters because the local model backend
# serializes inference through a single execution slot (see
# _ainvoke_with_retry) -- each chunk is a full round-trip queued behind the
# last, so reducing chunk count directly reduces wall-clock time, not just
# request count.
EXTRACTION_CHUNK_BUDGET = int(os.getenv("EXTRACTION_CHUNK_BUDGET", "8750"))
PROMPT_HUMAN_CHAR_LIMIT = int(os.getenv("PROMPT_HUMAN_CHAR_LIMIT", "2000"))
PROMPT_AI_TOKEN_LIMIT   = int(os.getenv("PROMPT_AI_TOKEN_LIMIT",   "1500"))
DEDUP_THRESHOLD         = float(os.getenv("DEDUP_THRESHOLD",       "0.85"))

# ── Tool-mode context ─────────────────────────────────────────────────────────
# Tool-mode questions are treated as self-contained -- each turn gets only its
# own most-recent message(s) as context (no prior conversation), and the
# persisted thread state is reset every turn so nothing stale can accumulate.
# 1 = just the incoming message; raise it to allow the model to see a small
# number of recent turns if short cross-turn continuity is ever wanted.
TOOL_MODE_HISTORY_MESSAGES = int(os.getenv("TOOL_MODE_HISTORY_MESSAGES", "2"))

# Assisted mode (agent.py's rewrite_as_standalone_question): how many earlier
# messages the proxy reads to turn a follow-up into a standalone data question.
ASSISTED_HISTORY_MESSAGES = int(os.getenv("ASSISTED_HISTORY_MESSAGES", "6"))

# ── TopK token tracking ───────────────────────────────────────────────────────

TOPK_SESSION_KEY = "topk:tokens:session"
TOPK_USER_KEY    = "topk:tokens:user"
TOPK_K           = int(os.getenv("TOPK_K",     "100"))
TOPK_WIDTH       = int(os.getenv("TOPK_WIDTH", "200"))
TOPK_DEPTH       = int(os.getenv("TOPK_DEPTH", "7"))
TOPK_DECAY       = float(os.getenv("TOPK_DECAY", "0.9"))
TOPK_DAY_TTL     = int(os.getenv("TOPK_DAY_TTL",   str(86400 * 30)))
TOPK_MONTH_TTL   = int(os.getenv("TOPK_MONTH_TTL", str(86400 * 395)))
TOPK_YEAR_TTL    = int(os.getenv("TOPK_YEAR_TTL",  str(86400 * 1100)))
TOPK_MAX_INCRBY  = 100000  # TOPK.INCRBY rejects increments outside 1-100000


# ── Tool-use logging ──────────────────────────────────────────────────────────

TOOL_LOG_INDEX_NAME        = os.getenv("TOOL_LOG_INDEX_NAME",  INDEX_NAMESPACE + "idx_tool_log")
TOOL_LOG_KEY_PREFIX        = os.getenv("TOOL_LOG_KEY_PREFIX",  INDEX_NAMESPACE + "toollog:")
TOOL_LOG_TTL_SECONDS       = int(os.getenv("TOOL_LOG_TTL_SECONDS", str(86400 * 365)))  # one year: tool log and audit trail stay searchable that long
TOOL_LOG_DISTANCE_THRESHOLD = float(os.getenv("TOOL_LOG_DISTANCE_THRESHOLD", "0.3"))  # cosine distance
TOOL_LOG_HINT_LIMIT         = int(os.getenv("TOOL_LOG_HINT_LIMIT", "3"))  # prior tool calls surfaced as hints
TOOL_LOG_CONFIDENT_COUNT    = int(os.getenv("TOOL_LOG_CONFIDENT_COUNT", "3"))  # success count at which a shape's hint wording escalates to "strongly prefer"
TOOL_LOG_RESULT_MAX_CHARS   = int(os.getenv("TOOL_LOG_RESULT_MAX_CHARS", "50000"))  # raw tool result text is truncated to this before being stored, so one huge FT.SEARCH/FT.AGGREGATE dump can't bloat the hash
TOOL_RESULT_PROMPT_MAX_ROWS = int(os.getenv("TOOL_RESULT_PROMPT_MAX_ROWS", "15"))  # a row-shaped tool result (columns+rows) re-entering the prompt is capped to this many rows -- separate from TOOL_LOG_RESULT_MAX_CHARS above, which only bounds what's stored for "view raw"; the true row count always survives the cap (see compress_tool_result)
TOOL_CALL_STDOUT_LOG       = os.getenv("TOOL_CALL_STDOUT_LOG", "false").lower() in ("true", "1", "yes")
DFLY_TOOL_MAX_ROUNDS       = int(os.getenv("DFLY_TOOL_MAX_ROUNDS", "5"))  # max tool-call rounds per user turn
TOOL_CALL_RESCUE_THRESHOLD    = int(os.getenv("TOOL_CALL_RESCUE_THRESHOLD",    "5"))  # tool calls before pulling index schema as a rescue
TOOL_CALL_RESCUE_BONUS_ROUNDS = int(os.getenv("TOOL_CALL_RESCUE_BONUS_ROUNDS", "2"))  # extra rounds granted once the rescue fires
TOOL_CALL_DUPLICATE_LIMIT     = int(os.getenv("TOOL_CALL_DUPLICATE_LIMIT",     "2"))  # identical successful calls in a row before nudging the model to stop and answer
TOOL_CALL_FAILURE_RETRY_LIMIT = int(os.getenv("TOOL_CALL_FAILURE_RETRY_LIMIT", "3"))  # consecutive tool-call failures (each gets a corrective nudge) before giving up honestly instead of risking a fabricated answer
TOOL_CALL_MALFORMED_RETRY_LIMIT = int(os.getenv("TOOL_CALL_MALFORMED_RETRY_LIMIT", "3"))  # malformed tool-call-like text retries before forcing a final answer
TOOL_CALL_FORCED_RETRY_LIMIT = int(os.getenv("TOOL_CALL_FORCED_RETRY_LIMIT", "2"))  # round-1 tool_choice="required" retries before trusting an untooled answer

# ── Choreo call auditing ──────────────────────────────────────────────────────
# One JSON document per dispatched call, folded from the request and response
# streams by auditor.py and indexed here so sql_query/hybrid_search can reach
# it. The documents share TOOL_LOG_TTL_SECONDS rather than carrying a knob of
# their own -- both are the same kind of record (a searchable trace of what the
# agent did) and an operator who shortens one always means the other too.

AUDIT_INDEX_NAME = os.getenv("AUDIT_INDEX_NAME", INDEX_NAMESPACE + "idx_audit")

# Fallback for is_tool_mode_nudge(): only checked when the regex misses. Cosine
# similarity against a small set of exemplar phrases, meant to catch novel
# data-seeking/frustrated phrasings the regex has no pattern for yet. Tuned
# conservative on purpose -- a missed nudge just means status quo, but an
# over-eager one interrupts innocuous chat, so precision matters more than recall.
TOOL_MODE_NUDGE_SIMILARITY_THRESHOLD = float(os.getenv("TOOL_MODE_NUDGE_SIMILARITY_THRESHOLD", "0.72"))

# ── User-flagged tool-mode-nudge exemplars (raw, pending human curation) ─────
# When a user flags one of their own past prompts as a good example of "this
# should have triggered Tool Mode", it's written to a HASH at
# f"{EXEMPLAR_KEY_PREFIX}{session_id}" -- one hash per session, one field per
# flagged prompt. Deliberately its own distinct prefix, NOT under
# INDEX_NAMESPACE, so a future human/admin can SCAN/HGETALL this prefix to
# review and promote entries into agent.py's _TOOL_MODE_NUDGE_EXEMPLARS without
# wading through this app's other internal indexes/state.
EXEMPLAR_KEY_PREFIX = os.getenv("EXEMPLAR_KEY_PREFIX", "dragonflyris_system_harness_exemplars:")

# Some models fake a tool call as plain-text JSON instead of using real structured
# tool-calling — appending this nudge to the user's message (web UI "Tool On" toggle)
# helps those models, but can be unnecessary noise for models with solid native tool
# support. Whether it helps depends on the model in use, so it's configurable per launch.
TOOL_JSON_NUDGE_ENABLED = os.getenv("TOOL_JSON_NUDGE_ENABLED", "false").lower() in ("true", "1", "yes")
TOOL_JSON_NUDGE_TEXT    = os.getenv(
    "TOOL_JSON_NUDGE_TEXT", "... tools equal SUCCESS."
)

# ── Dataset routing (session-level semantic scoping) ─────────────────────────
# At session start the user picks which datasets (search indexes) they care
# about; afterwards, messages that don't cosine-match any selected dataset's
# topic embedding (see agent.py's is_message_on_topic) are refused without an
# LLM call. Lower than TOOL_MODE_NUDGE_SIMILARITY_THRESHOLD on purpose -- a
# dataset's topic text is a terse index-name/field-name/description blob, not
# a natural-language exemplar, so real on-topic questions score lower against
# it than they would against a matched phrasing.
DATASET_TOPIC_SIMILARITY_THRESHOLD = float(os.getenv("DATASET_TOPIC_SIMILARITY_THRESHOLD", "0.30"))

# A TAG field's distinct values are only useful as routing keywords ("blue",
# "paris", ...) when it's a small category. Above this many distinct values
# it's treated as an identifier (VEHICLE_ID, RIDER_ID, ...) and skipped --
# both because IDs aren't meaningful topic signal and because pulling
# thousands of them via FT.TAGVALS on every uncached dataset is wasted work.
DATASET_TAG_KEYWORD_MAX_VALUES = int(os.getenv("DATASET_TAG_KEYWORD_MAX_VALUES", "50"))

# ── Grounding knowledge base ─────────────────────────────────────────────────
# Curated deployment-wide context held in the shared store and split by `kind`.
# A "rule" is an always-on instruction (house voice, a hard policy) rendered
# once into a static block and appended to every system prompt; a "fact" is
# reference material that only matters to some questions, retrieved per turn by
# hybrid search and attached to the user's own message instead. The split is
# what keeps the system prompt byte-stable from turn to turn -- anything
# query-dependent in there would invalidate the prompt cache on every message.

KNOWLEDGE_CHUNK_WORDS         = int(os.getenv("KNOWLEDGE_CHUNK_WORDS", "512"))  # a builtin file longer than this is split, so one long document can't crowd out every other entry in a retrieval pool
KNOWLEDGE_CHUNK_OVERLAP_WORDS = int(os.getenv("KNOWLEDGE_CHUNK_OVERLAP_WORDS", "50"))  # words carried into the next chunk, so a fact straddling a split boundary is still whole in one of them
KNOWLEDGE_MIN_SCORE           = float(os.getenv("KNOWLEDGE_MIN_SCORE", "0.35"))  # hybrid-score floor for per-query kind=="fact" retrieval ONLY -- deliberately NOT applied to agent.py's _fetch_memories, whose recall stays unfiltered because a weak memory match is still something this user actually said, whereas a weak reference-material match is just noise taking up prompt space
KNOWLEDGE_FACT_LIMIT          = int(os.getenv("KNOWLEDGE_FACT_LIMIT", "3"))  # facts attached to any one user turn

# The single source of truth for what counts as shipped builtin content.
# seed_knowledge.py checks it against what's actually on disk under
# knowledge/builtin/ and refuses to seed when the two disagree, so a file
# someone drops into that tree can never be silently mistaken for content this
# product shipped. Not env-configurable, for exactly that reason.
KNOWLEDGE_MANIFEST: frozenset[str] = frozenset({
    "tone/house_voice.md",
    "policy/no_fabrication.md",
    "glossary/musicequipment_reviews.md",
    "glossary/zoo_revenue.md",
    "glossary/takearide.md",
})

# "Data librarian" login: seeds the one account that starts out with the
# "librarian" role (see ACCOUNT_KEY_PREFIX below) -- the only role that can
# attach a human-written description to a dataset, use the full MCP tool
# set in chat, and reach /librarian. Read once at startup migration; runtime
# auth for /librarian and chat tool access goes through the account store.
DATA_LIBRARIAN_USERNAME = os.getenv("DATA_LIBRARIAN_USERNAME", "datalibrarian")
DATA_LIBRARIAN_PASSWORD = os.getenv("DATA_LIBRARIAN_PASSWORD", "dlpass26")

# Per-user account record (HTTP Basic Auth password hash + role: "user" or
# "librarian") -- one Redis hash per chat user_id, gating both login
# (_require_login in app.py) and which MCP tools a chat user can call
# (filter_tools_for_role in agent.py).
ACCOUNT_KEY_PREFIX = os.getenv("ACCOUNT_KEY_PREFIX", INDEX_NAMESPACE + "account:")

# ── Decision ledger ──────────────────────────────────────────────────────────
# One plain hash per confirmed (tool, shape) pair, keyed by agent.py's
# _shape_key so the same pair always addresses the same entry. It's only ever
# read by exact key, never by similarity search, so it's deliberately a plain
# hash: no TTL, no embeddings, and no FT index to keep in sync. Being a durable
# trust record it follows the account hash's no-TTL convention rather than the
# tool log's TOOL_LOG_TTL_SECONDS.
#
# `confirmations` is a ledger-local monotonic tally, NOT a live mirror of
# agent.py's _shape_success_count(): the toollog entries that count was
# originally read from expire on their own TTL, so the two numbers diverge over
# time by design. The ledger records that a pattern was once confirmed, not
# what the tool log currently holds.
DECISION_KEY_PREFIX = os.getenv("DECISION_KEY_PREFIX", INDEX_NAMESPACE + "decision:")

# Every usage report the librarian generates, kept with no expiry so reports
# can be compared over years -- longer than the one-year window any one
# report can see. One string per report (its JSON), plus a sorted set of report
# ids scored by creation time for listing (report.py's save_report).
REPORT_KEY_PREFIX = os.getenv("REPORT_KEY_PREFIX", INDEX_NAMESPACE + "report:")
REPORTS_INDEX_KEY = os.getenv("REPORTS_INDEX_KEY", INDEX_NAMESPACE + "reports")

# A tool-mode turn sql_query's GROUP BY cardinality guard stopped, waiting for
# the user's "yes" (agent.py's run_approved_cardinality_override). Kept in
# Dragonfly, not process memory, so the approval survives a restart and
# reaches whichever process serves the session's next turn.
CARDINALITY_OVERRIDE_KEY_PREFIX = os.getenv("CARDINALITY_OVERRIDE_KEY_PREFIX", INDEX_NAMESPACE + "cardinality_override:")
CARDINALITY_OVERRIDE_TTL_SECONDS = int(os.getenv("CARDINALITY_OVERRIDE_TTL_SECONDS", "3600"))

# ── Scheduler ────────────────────────────────────────────────────────────────
# Background due-job engine (scheduler.py): one sorted set of job_id -> run_at
# holding what is claimable, plus one plain hash per job holding its record.
# The hashes follow the decision ledger's no-TTL convention directly above --
# a job is a durable record of work this deployment decided to do, not a cache
# entry. Only app.py runs the poll loop; it's a server-lifetime service.

SCHEDULER_DUE_KEY           = os.getenv("SCHEDULER_DUE_KEY",           INDEX_NAMESPACE + "scheduler:due")
SCHEDULER_JOB_KEY_PREFIX    = os.getenv("SCHEDULER_JOB_KEY_PREFIX",    INDEX_NAMESPACE + "scheduler:job:")
SCHEDULER_POLL_INTERVAL_SECONDS = int(os.getenv("SCHEDULER_POLL_INTERVAL_SECONDS", "15"))  # seconds between claim ticks
SCHEDULER_CLAIM_LIMIT       = int(os.getenv("SCHEDULER_CLAIM_LIMIT",       "10"))  # jobs claimed per tick
SCHEDULER_MAX_ATTEMPTS      = int(os.getenv("SCHEDULER_MAX_ATTEMPTS",      "3"))   # attempts before a job is terminally failed
# A plain local file, deliberately outside Dragonfly: one JSON-lines record per
# job start and per job completion (job_id, ts, status), so "is the scheduler
# actually running jobs" is answerable by tailing a file even if the store
# itself is what's having trouble.
SCHEDULER_JOB_LOG_FILE      = os.getenv("SCHEDULER_JOB_LOG_FILE", "scheduler_jobs.log")
SESSION_IDLE_CONSOLIDATE_SECONDS = int(os.getenv("SESSION_IDLE_CONSOLIDATE_SECONDS", "1800"))  # 30 min of inactivity before an unfinished session's tail gets extracted in the background

# ── Connection helpers ────────────────────────────────────────────────────────

def build_redis_url(
    host: str = DRAGONFLY_HOST,
    port: int = DRAGONFLY_PORT,
    username: str | None = None,
    password: str | None = None,
    use_tls: bool = False,
) -> str:
    """
    Builds a Redis connection URL adapting dynamically to credentials.
    Delivers a secure URL if credentials are provided, otherwise an unauthenticated one.
    """
    scheme = "rediss" if use_tls else "redis"

    # Scenario 1: Both username and password are provided
    if username and password:
        return f"{scheme}://{username}:{password}@{host}:{port}"

    # Scenario 2: Only a password is provided (Standard Redis default auth)
    if password:
        return f"{scheme}://:{password}@{host}:{port}"

    # Scenario 3: Unauthenticated / Only host and port are used
    return f"{scheme}://{host}:{port}"


def parse_dragonfly_uri(uri: str) -> tuple[str, int, str | None, str | None, bool]:
    """Split a redis://.../rediss://... connection URI into its parts.

    Returns (host, port, username, password, use_tls) -- use_tls is True for
    a rediss:// scheme, False for redis://.
    """
    parts = urlsplit(uri)
    if parts.scheme not in ("redis", "rediss"):
        raise ValueError(f"Dragonfly URI must start with redis:// or rediss:// (got {uri!r})")
    return parts.hostname or "localhost", parts.port or 6379, parts.username, parts.password, parts.scheme == "rediss"
