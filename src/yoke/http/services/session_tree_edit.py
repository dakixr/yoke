"""Canonical tree intents backed by indexed SQL persistence."""

from __future__ import annotations

from dataclasses import dataclass

from yoke.agent.models import ConversationEntry
from yoke.agent.session_tree import SessionTree
from yoke.agent.session_tree.projections import NavigationOutcome
from yoke.http.errors import ApiError
from yoke.http.models.session import TreeEntryInfo
from yoke.http.services.projectors import project_tree_entry
from yoke.session import SessionRecord, SessionStore


@dataclass(slots=True)
class SessionTreeEdit:
    store: SessionStore
    record: SessionRecord
    tree: SessionTree
    target_id: str
    baseline: int
    state: tuple[ConversationEntry, bool, bool, int] | None = None

    @classmethod
    def indexed(
        cls,
        store: SessionStore,
        record: SessionRecord,
        target: ConversationEntry,
        state: tuple[ConversationEntry, bool, bool, int] | None,
    ) -> SessionTreeEdit:
        # Navigation without abandoned-path rendering needs only the selected
        # entry, its parent identity, and the previous leaf identity. Payloads
        # outside this intent stay in storage; only newly appended entries are saved.
        entries: list[ConversationEntry] = []
        ids = {target.id}
        for entry_id in (target.parent_id, record.leaf_id):
            if entry_id is not None and entry_id not in ids:
                entries.append(ConversationEntry(kind="instruction", id=entry_id))
                ids.add(entry_id)
        entries.append(target.model_copy(deep=True))
        tree = SessionTree.borrow_validated(entries, record.leaf_id)
        return cls(store, record, tree, target.id, len(entries), state)

    def navigate(
        self, branch_summary: str | None
    ) -> tuple[SessionRecord, NavigationOutcome]:
        target = self.tree.ref_from_persisted_id(self.target_id)
        selected = self.tree.export_entry_for_persistence(self.target_id)
        if (
            selected.id != self.record.leaf_id
            and selected.kind == "user"
            and selected.message is not None
            and selected.parent_id is None
        ):
            raise ApiError(
                409,
                "tree_root_navigation_unsupported",
                "This legacy tree has no persisted parent before the selected user entry.",
            )
        outcome = self.tree.navigate(target, branch_summary=branch_summary)
        if self.tree.leaf_id is None:
            raise ApiError(
                409,
                "tree_root_navigation_unsupported",
                "This legacy tree has no persisted parent before the selected user entry.",
            )
        if self.target_id == self.record.leaf_id:
            return self.record, outcome
        exported = self.tree.export_for_persistence()
        updated = self.store.save_indexed_tree_navigation(
            self.record.id,
            existing_record=self.record,
            leaf_id=self.tree.leaf_id,
            appended_entries=exported.entries[self.baseline :],
        )
        return updated, outcome

    def label(self, value: str | None) -> tuple[SessionRecord, TreeEntryInfo]:
        assert self.state is not None
        self.tree.set_label(self.tree.ref_from_persisted_id(self.target_id), value)
        entry = self.tree.export_entry_for_persistence(self.target_id)
        _, active, current, children = self.state
        updated = self.store.save_indexed_entry_metadata(
            self.record.id, entry, existing_record=self.record
        )
        projected = project_tree_entry(
            entry,
            leaf_id=entry.id if current else self.record.leaf_id,
            active=active,
            child_count=children,
        )
        return updated, projected
