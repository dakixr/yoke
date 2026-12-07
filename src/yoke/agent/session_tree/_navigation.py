"""Pure branch-navigation helpers for SessionTree."""

from __future__ import annotations

from collections.abc import Sequence

from yoke.agent.models import ConversationEntry

from ._topology import active_path
from .projections import BranchEntryView
from .values import EntryRef, MessageView


def abandoned_entries(
    entries: Sequence[ConversationEntry], leaf_id: str | None, target_id: str
) -> list[ConversationEntry]:
    """Return the current-path entries that selecting ``target_id`` leaves."""
    old_path = active_path(entries, leaf_id)
    target_path = active_path(entries, target_id)
    common_count = 0
    for old, selected in zip(old_path, target_path, strict=False):
        if old.id != selected.id:
            break
        common_count += 1
    return old_path[common_count:]


def editor_text(entry: ConversationEntry) -> str | None:
    """Return the text a user entry puts back in the editor, if any."""
    if entry.kind == "user" and entry.message is not None:
        return entry.message.display_text_content() or ""
    return None


def branch_view(entry: ConversationEntry, scope: str) -> BranchEntryView:
    """Describe one abandoned entry for a navigation preview."""
    summary = entry.metadata.get("summary")
    return BranchEntryView(
        ref=EntryRef(scope, entry.id),
        kind=entry.kind,
        message=MessageView.of(entry.message) if entry.message is not None else None,
        summary_text=summary if isinstance(summary, str) else None,
    )
