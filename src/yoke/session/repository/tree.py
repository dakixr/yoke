"""Persistence adapter for the authoritative session-tree module."""

from __future__ import annotations

import builtins
from dataclasses import dataclass
from typing import TYPE_CHECKING

from yoke.agent.message_sanitizer import normalize_tool_call_sequence
from yoke.agent.models import ConversationEntry, Message
from yoke.agent.session_tree import SessionTree
from yoke.storage.entry_transform import strip_usage_raw

if TYPE_CHECKING:
    from yoke.session.repository import SessionRecord


@dataclass(frozen=True, slots=True)
class ResolvedConversationTree:
    """Resolved topology for one saved conversation."""

    entries: builtins.list[ConversationEntry]
    leaf_id: str | None


def _resolve_saved_conversation_tree(
    existing: SessionRecord,
    messages: builtins.list[Message],
    *,
    conversation_entries: builtins.list[ConversationEntry] | None,
    leaf_id: str | None,
) -> ResolvedConversationTree:
    """Reconcile one runtime branch through the session-tree seam."""
    if conversation_entries is not None:
        tree = SessionTree.restore(
            [_without_raw_usage(entry) for entry in existing.conversation_entries],
            existing.leaf_id,
        )
        incoming = _sanitize_conversation_entries(conversation_entries)
    else:
        tree = SessionTree.import_legacy(
            [_without_raw_usage(entry) for entry in existing.conversation_entries],
            existing.leaf_id,
        )
        incoming = _sanitize_conversation_entries(
            list(SessionTree.from_messages(messages).entries)
        )
    if incoming:
        if tree.entries:
            tree.reconcile(incoming, leaf_id=leaf_id)
        else:
            tree = SessionTree.import_legacy(incoming, leaf_id)
    elif leaf_id is not None and tree.entries:
        tree = SessionTree.import_legacy(tree.entries, leaf_id)
    exported = tree.export()
    return ResolvedConversationTree(
        entries=list(exported.entries), leaf_id=exported.leaf_id
    )


def _sanitize_conversation_entries(
    entries: builtins.list[ConversationEntry],
) -> builtins.list[ConversationEntry]:
    normalized_entries = [_normalize_conversation_entry(entry) for entry in entries]
    messages = [
        entry.message for entry in normalized_entries if entry.message is not None
    ]
    normalized_messages = normalize_tool_call_sequence(
        messages,
        drop_incomplete_assistant=True,
    )
    tree = SessionTree.import_filtered_transcript(
        normalized_entries,
        normalized_messages,
    )
    return list(tree.entries)


def _normalize_conversation_entry(
    entry: ConversationEntry,
) -> ConversationEntry:
    entry = _without_raw_usage(entry)
    message = entry.message
    if message is None:
        return entry.model_copy(deep=True)
    normalized = message.model_copy(deep=True)
    if normalized.role == "assistant" and normalized.content is None:
        normalized.content = ""
    return entry.model_copy(update={"message": normalized}, deep=True)


def _without_raw_usage(entry: ConversationEntry) -> ConversationEntry:
    """Compare persisted intent without creating branches for diagnostic usage.

    Both legacy loaded entries and incoming in-memory entries pass this seam.
    The entry encoder independently enforces the same rule for every write path.
    """
    copied = entry.model_copy(deep=True)
    if copied.message is not None and copied.message.usage is not None:
        copied.message.usage.raw = {}
    strip_usage_raw(copied.metadata)
    return copied
