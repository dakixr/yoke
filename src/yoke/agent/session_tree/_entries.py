"""Entry construction and append validation for SessionTree."""

from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy

from yoke.agent.compaction.types import CompactionBoundary, CompactionReason
from yoke.agent.interruptions import is_interruption_notice
from yoke.agent.models import (
    CompactionHandoff,
    ConversationEntry,
    ConversationEntryKind,
    MemorySnapshot,
    Message,
)
from yoke.agent.usage import compact_usage_payload

from ._tool_sequence import open_tool_call_ids
from .errors import InvalidCheckpointError, InvalidToolSequenceError


def new_entry(
    kind: ConversationEntryKind,
    *,
    parent_id: str | None,
    message: Message | None = None,
    metadata: dict[str, object] | None = None,
) -> ConversationEntry:
    """Build one entry that owns copies of its message and metadata."""
    copied_message = message.model_copy(deep=True) if message is not None else None
    if copied_message is not None:
        copied_message.set_provider_result_projection(None)
    return ConversationEntry(
        kind=kind,
        parent_id=parent_id,
        message=copied_message,
        metadata=deepcopy(metadata or {}),
    )


def kind_for_message(message: Message) -> ConversationEntryKind:
    """Return the entry kind a non-system message is stored as."""
    if is_interruption_notice(message):
        return "control"
    if message.role == "user":
        return "user"
    if message.role == "tool":
        return "tool_result"
    if message.role == "assistant" and message.tool_calls:
        return "assistant_tool_calls"
    return "assistant"


def message_metadata(message: Message) -> dict[str, object]:
    """Return the usage and provider projection metadata an entry keeps."""
    metadata: dict[str, object] = {}
    usage = compact_usage_payload(message.usage)
    if usage is not None:
        metadata["usage"] = usage
    projection = message.provider_result_projection
    if isinstance(projection, str) and projection:
        metadata["provider_result_projection"] = projection
    return metadata


def validate_role_tool_fields(message: Message) -> None:
    """Reject tool-call fields on a role that cannot carry them."""
    if message.role == "user" and (
        message.tool_call_id is not None or message.tool_calls
    ):
        raise InvalidToolSequenceError("User messages cannot contain tool-call fields.")
    if message.role == "assistant" and message.tool_call_id is not None:
        raise InvalidToolSequenceError(
            "Assistant messages cannot contain a tool result identifier."
        )
    if message.role == "tool" and message.tool_calls:
        raise InvalidToolSequenceError("Tool results cannot create new tool calls.")


def validate_tool_sequence(
    active_entries: Sequence[ConversationEntry], message: Message
) -> None:
    """Require every open tool call to be answered before another message."""
    open_calls = set(open_tool_call_ids(active_entries))
    if message.role == "tool":
        if not message.tool_call_id or message.tool_call_id not in open_calls:
            raise InvalidToolSequenceError(
                "Tool result does not match an open tool call."
            )
    elif open_calls:
        raise InvalidToolSequenceError(
            "All open tool calls require results before another message."
        )
    if message.tool_calls:
        ids = [call.id for call in message.tool_calls]
        if any(not item for item in ids) or len(ids) != len(set(ids)):
            raise InvalidToolSequenceError(
                "Assistant tool-call identifiers must be unique and non-empty."
            )


def checkpoint_snapshot(
    entries: Sequence[ConversationEntry],
    active_entries: Sequence[ConversationEntry],
    summary_text: str,
    *,
    retained_messages: Sequence[Message],
    mid_turn: bool,
    reason: CompactionReason,
    boundary: CompactionBoundary,
    input_tokens: int | None,
    total_tokens: int | None,
    metadata: dict[str, object] | None,
) -> MemorySnapshot:
    """Build the memory snapshot a new checkpoint stores."""
    if not isinstance(summary_text, str) or not summary_text.strip():
        raise InvalidCheckpointError("Checkpoint summary text is required.")
    retained = _copy_retained_messages(retained_messages)
    generation = _next_checkpoint_generation(entries)
    handoff = CompactionHandoff(
        summary_text=summary_text,
        reason=reason,
        boundary=boundary,
        summarized_messages=len(active_entries),
        retained_user_messages=sum(message.role == "user" for message in retained),
        retained_messages=retained,
        generation=generation,
        input_tokens=input_tokens,
        total_tokens=total_tokens,
    )
    snapshot_metadata = deepcopy(metadata or {})
    snapshot_metadata.update({"generation": generation, "mid_turn": mid_turn})
    return MemorySnapshot(
        id=f"memory-{generation}",
        summary_text=summary_text,
        compaction_handoff=handoff,
        metadata=snapshot_metadata,
    )


def _next_checkpoint_generation(entries: Sequence[ConversationEntry]) -> int:
    generations = [
        value
        for entry in entries
        if entry.kind == "memory_snapshot"
        for value in [_generation_from_entry(entry)]
        if value is not None
    ]
    return max(generations, default=0) + 1


def _generation_from_entry(entry: ConversationEntry) -> int | None:
    try:
        snapshot = MemorySnapshot.model_validate(entry.metadata)
    except ValueError:
        return None
    if snapshot.compaction_handoff is not None:
        return snapshot.compaction_handoff.generation
    value = snapshot.metadata.get("generation")
    return value if isinstance(value, int) and value > 0 else 1


def _copy_retained_messages(messages: Sequence[Message]) -> list[Message]:
    retained: list[Message] = []
    for message in messages:
        if not isinstance(message, Message):
            raise InvalidCheckpointError("Retained checkpoint values must be messages.")
        retained.append(message.model_copy(deep=True))
    return retained
