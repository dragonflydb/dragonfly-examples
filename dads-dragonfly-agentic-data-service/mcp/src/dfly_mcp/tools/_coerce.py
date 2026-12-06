# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Lenient coercion for tool arguments that need to accept a list/dict but might
arrive as a plain string instead -- from a VERBATIM_MODE call, or from an LLM
that stringifies structured values in a tool_call.

Plain int/float/bool strings already coerce fine on their own: FastMCP builds
each tool's argument schema from its type hints, and Pydantic's default (non-
strict) validation already parses e.g. "8" -> 8 or "true" -> True before the
function body ever runs. This module only covers the list/dict shapes that
validation does NOT auto-parse from a string -- a JSON-array/object string is
rejected outright if the parameter's type hint doesn't already include `str`,
and silently mistreated as a single scalar if it does (e.g. a TAG value union
`str | list[str]` matches the whole JSON string as one literal tag value).

Callers should widen the affected parameter's type hint to include `| str`
wherever `str` isn't already a member of the union, then call the matching
coerce_* function on it before use.
"""

import json


def coerce_list(value, name: str = "value"):
    """None and real lists pass through unchanged. A JSON-array string (e.g.
    '["a", "b"]') is parsed; any other non-empty string is split on commas
    (e.g. "a, b" -> ["a", "b"], and a single bare value -> [value])."""
    if value is None or isinstance(value, list):
        return value
    if isinstance(value, str):
        s = value.strip()
        if s.startswith("["):
            try:
                parsed = json.loads(s)
            except json.JSONDecodeError as e:
                raise ValueError(f"'{name}' looks like a list but isn't valid JSON: {e}") from e
            if not isinstance(parsed, list):
                raise ValueError(f"'{name}' must be a list, got {parsed!r}.")
            return parsed
        return [part.strip() for part in s.split(",") if part.strip()] if s else []
    raise ValueError(f"'{name}' must be a list, got {value!r}.")


def coerce_dict(value, name: str = "value"):
    """None and real dicts pass through unchanged. A JSON-object string is parsed."""
    if value is None or isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as e:
            raise ValueError(f"'{name}' looks like an object but isn't valid JSON: {e}") from e
        if not isinstance(parsed, dict):
            raise ValueError(f"'{name}' must be an object, got {parsed!r}.")
        return parsed
    raise ValueError(f"'{name}' must be an object, got {value!r}.")
