"""Provider token usage normalization and privacy-safe persistence."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from yoke.agent.models import Message, TokenUsage, TokenUsageDetails
from yoke.agent_runs.reporting import report_provider_usage
from yoke.ai.providers.base import CompletionProvider, provider_identity
from yoke.ai.providers.usage_context import current_usage_metric_context
from yoke.session.repository.utils import default_database_path
from yoke.storage import DatabaseError, open_database

LOGGER = logging.getLogger(__name__)


class UsageLogWriteError(OSError):
    """Raised when a provider usage record cannot be persisted."""


def parse_token_usage(
    raw: object,
    *,
    provider_name: str | None = None,
    model_id: str | None = None,
) -> TokenUsage | None:
    """Normalize provider-specific usage payloads into TokenUsage."""
    if not isinstance(raw, Mapping):
        return None
    raw_dict = dict(raw)
    input_details = _details(
        _mapping_value(raw_dict, "input_tokens_details")
        or _mapping_value(raw_dict, "prompt_tokens_details")
    )
    output_details = _details(
        _mapping_value(raw_dict, "output_tokens_details")
        or _mapping_value(raw_dict, "completion_tokens_details")
    )
    reasoning_tokens = _first_int(
        _int_value(raw_dict, "reasoning_tokens"), output_details.reasoning_tokens
    )
    cached_input_tokens = _first_int(
        _int_value(raw_dict, "cached_input_tokens"),
        _int_value(raw_dict, "cache_read_input_tokens"),
        input_details.cached_tokens,
    )
    cache_creation_input_tokens = _first_int(
        _int_value(raw_dict, "cache_creation_input_tokens"),
        input_details.cache_creation_tokens,
    )
    input_tokens = _total_input_tokens(raw_dict, input_details)
    output_tokens = _first_int(
        _int_value(raw_dict, "output_tokens"), _int_value(raw_dict, "completion_tokens")
    )
    total_tokens = _int_value(raw_dict, "total_tokens")
    if all(
        value is None
        for value in (
            input_tokens,
            output_tokens,
            reasoning_tokens,
            total_tokens,
            cached_input_tokens,
            cache_creation_input_tokens,
        )
    ):
        return None
    return TokenUsage(
        provider_name=provider_name,
        model_id=model_id,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        total_tokens=total_tokens,
        cached_input_tokens=cached_input_tokens,
        cache_creation_input_tokens=cache_creation_input_tokens,
        input_details=input_details,
        output_details=output_details,
        raw=raw_dict,
    )


def append_usage(
    record: dict[str, object], *, database_path: Path | None = None
) -> None:
    """Insert one privacy-safe metric atomically, retaining its reporting schema."""
    try:
        database = open_database(database_path or default_database_path())
        usage = record.get("usage")
        tokens = usage if isinstance(usage, dict) else {}
        with database.write() as connection:
            connection.execute(
                "INSERT INTO usage_events (event_id, completed_at, provider, model, "
                "surface, session_id, input_tokens, output_tokens, cached_tokens, data) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record["event_id"],
                    record["completed_at"],
                    record["provider"],
                    record.get("model"),
                    record.get("surface"),
                    record.get("session_id"),
                    tokens.get("input_tokens"),
                    tokens.get("output_tokens"),
                    tokens.get("cached_input_tokens"),
                    json.dumps(record, ensure_ascii=False, separators=(",", ":")),
                ),
            )
    except DatabaseError as exc:
        LOGGER.debug("Skipping provider usage: %s", exc)
    except (OSError, sqlite3.Error) as exc:
        raise UsageLogWriteError("Could not persist provider usage metric.") from exc


def read_usage_events(
    *,
    database_path: Path | None = None,
    provider: str | None = None,
    session_id: str | None = None,
    since: str | None = None,
) -> Iterator[dict[str, object]]:
    """Read reporting records in completion order from a consistent snapshot."""
    database = open_database(database_path or default_database_path())
    where: list[str] = []
    parameters: list[str] = []
    for column, value, operator in (
        ("provider", provider, "="),
        ("session_id", session_id, "="),
        ("completed_at", since, ">="),
    ):
        if value is not None:
            where.append(f"{column} {operator} ?")
            parameters.append(value)
    query = "SELECT data FROM usage_events"
    if where:
        query += " WHERE " + " AND ".join(where)
    with database.read() as connection:
        for (data,) in connection.execute(
            query + " ORDER BY completed_at, event_id", parameters
        ):
            yield json.loads(data)


def record_provider_usage(provider: CompletionProvider, response: Message) -> None:
    """Append one durable metric for a completed provider response."""
    usage = response.usage
    report_provider_usage(usage)
    identity = provider_identity(provider)
    provider_name = (
        _text(usage.provider_name) if usage is not None else None
    ) or identity.name
    model_id = (_text(usage.model_id) if usage is not None else None) or identity.model
    record: dict[str, object] = {
        "schema_version": 1,
        "event_id": uuid4().hex,
        "completed_at": datetime.now(UTC).isoformat(),
        **current_usage_metric_context().record_fields(),
        "provider": provider_name,
        "model": model_id,
        "usage_reported": usage is not None,
        "usage": _usage_payload(usage),
    }
    append_usage(record)


def _usage_payload(usage: TokenUsage | None) -> dict[str, int]:
    if usage is None:
        return {}
    fields = (
        ("input_tokens", usage.input_tokens),
        ("cached_input_tokens", usage.cached_input_tokens),
        ("cache_creation_input_tokens", usage.cache_creation_input_tokens),
        ("output_tokens", usage.output_tokens),
        ("reasoning_tokens", usage.reasoning_tokens),
        ("total_tokens", usage.total_tokens),
    )
    return {name: value for name, value in fields if value is not None}


def _details(raw: object) -> TokenUsageDetails:
    if not isinstance(raw, Mapping):
        return TokenUsageDetails()
    raw_dict = dict(raw)
    return TokenUsageDetails(
        cached_tokens=_int_value(raw_dict, "cached_tokens"),
        cache_creation_tokens=_int_value(raw_dict, "cache_creation_tokens"),
        reasoning_tokens=_int_value(raw_dict, "reasoning_tokens"),
        audio_tokens=_int_value(raw_dict, "audio_tokens"),
        accepted_prediction_tokens=_int_value(raw_dict, "accepted_prediction_tokens"),
        rejected_prediction_tokens=_int_value(raw_dict, "rejected_prediction_tokens"),
    )


def _mapping_value(raw: dict[object, object], key: str) -> object:
    value = raw.get(key)
    return value if isinstance(value, Mapping) else None


def _total_input_tokens(
    raw: dict[object, object], input_details: TokenUsageDetails
) -> int | None:
    prompt_tokens = _int_value(raw, "prompt_tokens")
    if prompt_tokens is not None:
        return prompt_tokens
    input_tokens = _int_value(raw, "input_tokens")
    if input_tokens is None:
        return None
    cache_read = _int_value(raw, "cache_read_input_tokens") or 0
    cache_creation = (
        _first_int(
            _int_value(raw, "cache_creation_input_tokens"),
            input_details.cache_creation_tokens,
        )
        or 0
    )
    return input_tokens + cache_read + cache_creation


def _first_int(*values: int | None) -> int | None:
    for value in values:
        if value is not None:
            return value
    return None


def _int_value(raw: dict[object, object], key: str) -> int | None:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip() or None
