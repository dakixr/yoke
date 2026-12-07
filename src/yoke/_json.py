"""Type guards for untrusted decoded JSON.

``isinstance(value, dict)`` narrows to ``dict[Unknown, Unknown]``; these guards
narrow wire payloads to the ``str``-keyed shapes the rest of Yoke consumes.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TypeGuard

type JsonValue = (
    str | int | float | bool | None | list[JsonValue] | dict[str, JsonValue]
)
"""Any value ``json.loads`` can return."""

type JsonObject = dict[str, JsonValue]
"""A decoded JSON object."""


def is_mapping(value: object) -> TypeGuard[Mapping[str, object]]:
    """Return whether a decoded JSON value is an object (read-only view)."""
    return isinstance(value, Mapping)


def is_json_dict(value: object) -> TypeGuard[dict[str, object]]:
    """Return whether a decoded JSON value is a mutable object."""
    return isinstance(value, dict)


def is_json_list(value: object) -> TypeGuard[list[object]]:
    """Return whether a decoded JSON value is an array."""
    return isinstance(value, list)
