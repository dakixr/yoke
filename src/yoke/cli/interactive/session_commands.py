"""Session slash-command helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from yoke.agent.models import Message
from yoke.cli.backend.daemon import DaemonActiveSession, DaemonSessionBackend
from yoke.cli.render import print_scrollback_notice

if TYPE_CHECKING:
    from rich.console import Console


def handle_pin_session(
    active_session: DaemonActiveSession,
    agent: DaemonSessionBackend,
    messages: list[Message],
) -> str:
    """Toggle the active session pin state and return a status message."""
    pinned = agent.pin(messages)
    state = "pinned" if pinned else "unpinned"
    return f"Session {state}: {active_session.id}"


def print_session_info(
    console: Console,
    active_session: DaemonActiveSession,
    *,
    backend: DaemonSessionBackend,
) -> None:
    """Print active session metadata in scrollback."""
    backend.refresh_session()
    record = active_session.record
    lines = [
        "Session info:",
        f"Session id: {active_session.id}",
        f"Title: {record.title or 'Untitled session'}",
        f"Pinned: {_yes_no(record.pinned)}",
        f"Root: {active_session.root}",
        f"Database: {backend.database_path()}",
        f"Provider: {record.provider_name or 'unknown'}",
        f"Model: {record.model_id or 'unknown'}",
        f"Messages: {len(active_session.messages())}",
        f"Conversation entries: {backend.conversation_entry_count()}",
        f"Created: {record.created_at or 'unknown'}",
        f"Updated: {record.updated_at or 'unknown'}",
        f"Reasoning effort: {record.reasoning_effort or 'unknown'}",
        f"Context window: {_context_window_text(record.context_window_tokens)}",
    ]
    print_scrollback_notice(console, "\n".join(lines))


def _yes_no(value: bool) -> str:
    return "yes" if value else "no"


def _context_window_text(tokens: int | None) -> str:
    if tokens is None:
        return "unknown"
    return f"{tokens} tokens"
