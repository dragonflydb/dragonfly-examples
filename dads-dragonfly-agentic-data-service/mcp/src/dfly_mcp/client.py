# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Shared Redis client for talking to Dragonfly, built once from settings."""

from functools import lru_cache

import redis
from redis.backoff import ExponentialBackoff
from redis.retry import Retry

from .config import settings

@lru_cache(maxsize=2) #was 1 before july 26 2026
def get_client() -> redis.Redis:
    ssl_kwargs = {}
    if settings.ssl:
        ssl_kwargs["ssl_cert_reqs"] = settings.ssl_cert_reqs
        ssl_kwargs["ssl_ca_certs"] = settings.ssl_ca_certs
        if settings.ssl_cert_reqs == "none":
            ssl_kwargs["ssl_check_hostname"] = False

    pool = redis.ConnectionPool(
        host=settings.host,
        port=settings.port,
        db=settings.db,
        username=settings.username,
        password=settings.password,
        socket_timeout=settings.socket_timeout,
        socket_connect_timeout=settings.socket_connect_timeout,
        socket_keepalive=True,
        health_check_interval=settings.health_check_interval,
        # Without this, a Dragonfly restart leaves the pool holding sockets
        # that raise ConnectionError on next use -- see
        # conversational-agent/agent.py's RESILIENT_CONNECTION_ARGS, the
        # async counterpart to this policy.
        retry_on_error=[redis.exceptions.ConnectionError, redis.exceptions.TimeoutError],
        retry=Retry(
            ExponentialBackoff(base=settings.retry_backoff_base, cap=settings.retry_backoff_cap),
            retries=settings.retry_count,
        ),
        decode_responses=True,
        connection_class=redis.SSLConnection if settings.ssl else redis.Connection,
        **ssl_kwargs,
    )
    return redis.Redis(connection_pool=pool)
