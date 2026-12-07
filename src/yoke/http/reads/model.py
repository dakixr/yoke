"""SQL reads with canonical projection for explicit full-record callers."""

from __future__ import annotations

from yoke.agent.models import ConversationEntry
from yoke.http.errors import ApiError, session_not_found
from yoke.http.models.session import ContextResponse
from yoke.http.reads.cache import SessionReadCache, SessionReadSnapshot
from yoke.http.reads.context import project_indexed_context
from yoke.http.reads.message_index import SessionMessageIndex
from yoke.http.reads.message_index.models import (
    MessagePage,
    NavigationIndexPreview,
    TreeIndexPage,
)
from yoke.http.services.session_tree_edit import SessionTreeEdit
from yoke.session import SessionRecord, SessionStore


class SessionReadModel:
    """Direct SQL read facade for messages, context, and tree operations."""

    def __init__(
        self, store: SessionStore, index: SessionMessageIndex, cache: SessionReadCache
    ) -> None:
        self.store = store
        self.index = index
        self.cache = cache

    def snapshot(self, session_id: str) -> SessionReadSnapshot:
        try:
            return self.cache.get(session_id)
        except FileNotFoundError as exc:
            raise session_not_found() from exc

    def record(self, session_id: str) -> SessionRecord:
        return self.snapshot(session_id).record

    def summary(self, session_id: str) -> SessionRecord:
        record = self.store.summary_record(session_id)
        if record is None:
            raise session_not_found()
        return record

    def page(
        self, session_id: str, *, limit: int, order: str, anchor_id: str | None
    ) -> MessagePage:
        indexed = self.index.page(
            session_id, limit=limit, order=order, anchor_id=anchor_id
        )
        if indexed is None:
            raise session_not_found()
        return indexed

    def message(self, session_id: str, message_id: str) -> ConversationEntry:
        indexed = self.index.entry(session_id, message_id)
        if indexed is not None:
            return indexed
        self.summary(session_id)
        raise ApiError(404, "message_not_found", "Message was not found.")

    def context(
        self,
        session_id: str,
        *,
        include_system: bool,
        include_tool_results: bool,
        limit: int,
        max_chars: int,
    ) -> ContextResponse:
        indexed = self.index.context_window(
            session_id, limit=limit, include_instructions=include_system
        )
        if indexed is None:
            raise session_not_found()
        return project_indexed_context(
            indexed,
            include_system=include_system,
            include_tool_results=include_tool_results,
            max_chars=max_chars,
        )

    def tree_page(
        self, session_id: str, *, limit: int, anchor_id: str | None
    ) -> TreeIndexPage:
        indexed = self.index.tree_page(session_id, limit=limit, anchor_id=anchor_id)
        if indexed is None:
            raise session_not_found()
        return indexed

    def navigation_preview(
        self, session_id: str, *, target_id: str, include_abandoned: bool
    ) -> NavigationIndexPreview:
        indexed = self.index.navigation_preview(
            session_id,
            target_id=target_id,
            abandoned_limit=100 if include_abandoned else 0,
        )
        if indexed is not None:
            return indexed
        self.summary(session_id)
        raise ApiError(404, "entry_not_found", "Tree entry was not found.")

    def edit(
        self, session_id: str, target_id: str, *, label: bool = False
    ) -> SessionTreeEdit:
        summary = self.summary(session_id)
        state = self.index.entry_tree_state(session_id, target_id) if label else None
        target = (
            (state[0] if state is not None else None)
            if label
            else self.index.navigation_target(session_id, target_id)
        )
        if target is None:
            raise ApiError(404, "entry_not_found", "Tree entry was not found.")
        return SessionTreeEdit.indexed(self.store, summary, target, state)
