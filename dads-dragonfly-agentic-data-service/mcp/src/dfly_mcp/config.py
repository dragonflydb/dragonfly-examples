# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Connection settings for the target Dragonfly instance, sourced from env vars / .env."""

import os

from pydantic_settings import BaseSettings, SettingsConfigDict

# Prefix used by dragonfly-harness (see conversational-agent/settings.py) for its own
# internal indexes (tool log, semantic cache, etc). Index metadata searches ignore
# anything starting with this so harness-internal indexes don't clutter results.
INDEX_NAMESPACE = os.getenv("INDEX_NAMESPACE", "dflyrissystemharness:")


class DragonflySettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DRAGONFLY_", env_file=".env", extra="ignore")

    host: str = "localhost"
    port: int = 6379
    db: int = 0
    username: str | None = None
    password: str | None = None
    ssl: bool = False
    ssl_cert_reqs: str = "none"  # "none" (accept self-signed certs) | "required"
    ssl_ca_certs: str | None = None
    # Defaults match conversational-agent/settings.py's REDIS_SOCKET_TIMEOUT /
    # REDIS_SOCKET_CONNECT_TIMEOUT / REDIS_HEALTH_CHECK_INTERVAL /
    # REDIS_RETRY_COUNT / REDIS_RETRY_BACKOFF_BASE / REDIS_RETRY_BACKOFF_CAP --
    # this process is a separate venv/package with its own sync redis client,
    # so it can't import that module, but a Dragonfly restart should still be
    # handled the same way here as everywhere else in the harness.
    socket_timeout: float = 5.0
    socket_connect_timeout: float = 5.0
    health_check_interval: int = 30
    retry_count: int = 3
    retry_backoff_base: float = 0.1
    retry_backoff_cap: float = 2.0


settings = DragonflySettings()
