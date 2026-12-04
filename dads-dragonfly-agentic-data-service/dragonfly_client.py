# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Shared Dragonfly client builder for the standalone data-loading scripts
(load_reviews.py, add_embeddings.py, build_search_index.py). Centralizes the
connection block they otherwise each duplicated, and makes it resilient to a
Dragonfly restart the same way conversational-agent/agent.py's
RESILIENT_CONNECTION_ARGS and mcp/src/dfly_mcp/client.py's get_client() are:
socket timeouts instead of hanging forever, and a command that lands on a
socket the restart broke gets retried against a fresh connection instead of
failing the script outright.

TLS quick-start: all three scripts take a single connection URI (-U/--uri) --
use a rediss:// scheme instead of redis:// to enable TLS, e.g.:
    python load_reviews.py -U rediss://host:6385   # self-signed cert
"""

import os
from urllib.parse import urlsplit

import redis
from redis.backoff import ExponentialBackoff
from redis.retry import Retry

# Same numbers as conversational-agent/settings.py's REDIS_SOCKET_TIMEOUT /
# REDIS_SOCKET_CONNECT_TIMEOUT / REDIS_HEALTH_CHECK_INTERVAL / REDIS_RETRY_*
# and mcp/src/dfly_mcp/config.py's matching fields -- this script runs in yet
# another venv (see README: `uv run ../load_reviews.py` from
# conversational-agent/) with no import path to either, so the policy is
# duplicated in values only, not code.
SOCKET_TIMEOUT = 5.0
SOCKET_CONNECT_TIMEOUT = 5.0
HEALTH_CHECK_INTERVAL = 30
RETRY_COUNT = 3
RETRY_BACKOFF_BASE = 0.1
RETRY_BACKOFF_CAP = 2.0

DEFAULT_URI = "redis://localhost:6379"


def parse_uri(uri: str) -> tuple[str, int, str | None, str | None, bool]:
    """Split a redis://.../rediss://... connection URI into its parts.

    Returns (host, port, username, password, use_tls) -- use_tls is True for
    a rediss:// scheme, False for redis://.
    """
    # Deliberately a local copy of conversational-agent/settings.py's
    # parse_dragonfly_uri: same venv split as the timeout constants above.
    parts = urlsplit(uri)
    if parts.scheme not in ("redis", "rediss"):
        raise ValueError(f"Dragonfly URI must start with redis:// or rediss:// (got {uri!r})")
    return parts.hostname or "localhost", parts.port or 6379, parts.username, parts.password, parts.scheme == "rediss"


def connect(uri: str) -> redis.Redis:
    """Build a Dragonfly client from a connection URI.

    The scheme decides TLS. DRAGONFLY_SSL_CERT_REQS/DRAGONFLY_SSL_CA_CERT only
    configure certificate verification once rediss:// has turned TLS on.
    """
    host, port, username, password, use_tls = parse_uri(uri)
    ssl_kwargs = {}
    if use_tls:
        cert_reqs = os.getenv("DRAGONFLY_SSL_CERT_REQS", "none").lower()
        ssl_kwargs["ssl_cert_reqs"] = cert_reqs
        ssl_kwargs["ssl_ca_certs"] = os.getenv("DRAGONFLY_SSL_CA_CERT") or None
        if cert_reqs == "none":
            ssl_kwargs["ssl_check_hostname"] = False

    return redis.Redis(
        host=host,
        port=port,
        username=username,
        password=password,
        ssl=use_tls,
        decode_responses=True,
        socket_timeout=SOCKET_TIMEOUT,
        socket_connect_timeout=SOCKET_CONNECT_TIMEOUT,
        socket_keepalive=True,
        health_check_interval=HEALTH_CHECK_INTERVAL,
        retry_on_error=[redis.exceptions.ConnectionError, redis.exceptions.TimeoutError],
        retry=Retry(ExponentialBackoff(base=RETRY_BACKOFF_BASE, cap=RETRY_BACKOFF_CAP), retries=RETRY_COUNT),
        **ssl_kwargs,
    )
