"""SessionTree aggregate and intent-level mutation interface."""

from __future__ import annotations

import secrets
from collections.abc import Sequence
from typing import assert_never, overload

from yoke.agent.compaction.types import CompactionBoundary, CompactionReason
from yoke.agent.interruptions import (
    INTERRUPTED_RESPONSE_NOTE,
    INTERRUPTED_TURN_NOTICE,
    is_interruption_notice,
)
from yoke.agent.models import (
    ConversationEntry,
    ConversationEntryKind,
    MemorySnapshot,
    Message,
)
from yoke.agent.prompting import render_active_skill_message
from yoke.agent.skills.models import ActiveSkill
from yoke.agent.tool_context import normalize_legacy_tool_context_entries

from ._entries import (
    checkpoint_snapshot,
    kind_for_message,
    message_metadata,
    new_entry,
    validate_role_tool_fields,
    validate_tool_sequence,
)
from ._memory import parse_memory_message
from ._merge import reconcile_entries, reconcile_legacy_entries_by_message
from ._navigation import abandoned_entries, branch_view, editor_text
from ._projection import (
    audit_view,
    conversation_view,
    provider_view,
    runtime_view,
    scrollback_view,
    take_runtime_context,
)
from ._topology import (
    active_path,
    copy_and_validate,
    filter_imported_transcript,
    repair_legacy,
    strip_instruction_topology,
)
from .errors import (
    ForeignEntryError,
    InvalidCheckpointError,
    InvalidMessageError,
    UnknownEntryError,
)
from .projections import (
    AuditProjection,
    AuditView,
    ConversationProjection,
    ConversationView,
    NavigationOutcome,
    NavigationPreview,
    ProviderProjection,
    ProviderView,
    RuntimeContextSeed,
    RuntimeProjection,
    RuntimeView,
    ScrollbackProjection,
    ScrollbackView,
)
from .values import EntryRef, TreeExport


class SessionTree:
    """Own session topology, selection, reconciliation, and projections."""

    def __init__(
        self,
        entries: list[ConversationEntry],
        leaf_id: str | None,
        *,
        scope: str | None = None,
        legacy_message_reconciliation: bool = False,
    ) -> None:
        self._entries = entries
        self._leaf_id = leaf_id
        self._scope = scope or secrets.token_hex(16)
        self._legacy_message_reconciliation = legacy_message_reconciliation

    @classmethod
    def restore(
        cls,
        entries: Sequence[ConversationEntry] | None,
        leaf_id: str | None = None,
        assume_linear: bool = False,
    ) -> SessionTree:
        """Restore and validate a persistence-compatible entry tree."""
        copied, current = copy_and_validate(
            entries, leaf_id, assume_linear=assume_linear
        )
        normalize_legacy_tool_context_entries(copied)
        return cls(copied, current)

    @classmethod
    def borrow_validated(
        cls,
        entries: Sequence[ConversationEntry],
        leaf_id: str | None,
    ) -> SessionTree:
        """Borrow entry values after an owner has validated their topology."""
        return cls(list(entries), leaf_id)

    @classmethod
    def take_validated_runtime(
        cls,
        entries: list[ConversationEntry],
        leaf_id: str | None = None,
    ) -> RuntimeContextSeed:
        """Take an owned, validated active path into a runtime seed."""
        return take_runtime_context(entries, leaf_id)

    @classmethod
    def from_messages(cls, messages: Sequence[Message] | None) -> SessionTree:
        """Create a linear tree from legacy transcript messages."""
        tree = cls([], None)
        for message in messages or ():
            if not isinstance(message, Message):
                raise TypeError("Session messages must be Message values.")
            if is_interruption_notice(message):
                tree.append_control({}, message=message)
            elif message.role == "system":
                tree._append_entry("instruction", message=message)
            else:
                tree._append_imported_message(message)
        return tree

    @classmethod
    def import_legacy(
        cls,
        entries: Sequence[ConversationEntry] | None,
        leaf_id: str | None = None,
        *,
        assume_linear: bool = False,
    ) -> SessionTree:
        """Repair topology and enable legacy transcript reconciliation."""
        repaired, current = repair_legacy(
            entries,
            leaf_id,
            assume_linear=assume_linear,
        )
        return cls(repaired, current, legacy_message_reconciliation=True)

    @classmethod
    def import_filtered_transcript(
        cls,
        entries: Sequence[ConversationEntry],
        retained_messages: Sequence[Message],
    ) -> SessionTree:
        """Import filtered messages and reconnect retained descendants."""
        filtered, current = filter_imported_transcript(entries, retained_messages)
        return cls(filtered, current)

    @classmethod
    def from_runtime_messages(
        cls,
        messages: Sequence[Message],
        snapshot: MemorySnapshot | None,
    ) -> SessionTree:
        """Import a legacy runtime transcript and its memory marker."""
        marker_present = any(
            message.role in {"system", "user"}
            and parse_memory_message(message.plain_text_content or "") is not None
            for message in messages
        )
        tree = cls([], None)
        if snapshot is not None and not marker_present:
            tree.append_snapshot(snapshot)
        for message in messages:
            parsed = parse_memory_message(message.plain_text_content or "")
            if message.role in {"system", "user"} and parsed is not None:
                if snapshot is not None:
                    tree.append_snapshot(snapshot)
                continue
            if is_interruption_notice(message):
                tree.append_control({}, message=message)
                continue
            if message.role == "system":
                continue
            tree._append_imported_message(message)
        return tree

    @classmethod
    def restore_runtime(
        cls,
        entries: Sequence[ConversationEntry],
        fallback_snapshot: MemorySnapshot | None = None,
    ) -> SessionTree:
        """Restore runtime entries while removing instruction topology."""
        return cls.restore(strip_instruction_topology(entries, fallback_snapshot))

    @property
    def current(self) -> EntryRef | None:
        """Return the opaque current entry reference."""
        leaf_id = self._leaf_id
        if leaf_id is None:
            return None
        return EntryRef(self._scope, leaf_id)

    @property
    def entries(self) -> tuple[ConversationEntry, ...]:
        """Return defensive raw entries for persistence compatibility only."""
        return tuple(entry.model_copy(deep=True) for entry in self._entries)

    @property
    def leaf_id(self) -> str | None:
        """Return the raw current identifier for persistence compatibility."""
        return self._leaf_id

    def export_for_persistence(self) -> TreeExport:
        """Export defensive persistence-compatible entries and current leaf."""
        return TreeExport(entries=self.entries, leaf_id=self._leaf_id)

    def export_active_for_persistence(self) -> TreeExport:
        """Export defensive active entries for a legacy runtime adapter."""
        entries = tuple(
            entry.model_copy(deep=True)
            for entry in active_path(self._entries, self._leaf_id)
        )
        return TreeExport(entries=entries, leaf_id=self._leaf_id)

    def export_append_delta(self, start_index: int) -> TreeExport:
        """Export defensive entries appended after a persistence cursor."""
        if start_index < 0 or start_index > len(self._entries):
            raise ValueError("Persistence cursor is outside the session tree.")
        return TreeExport(
            entries=tuple(
                entry.model_copy(deep=True) for entry in self._entries[start_index:]
            ),
            leaf_id=self._leaf_id,
        )

    def export_entry_for_persistence(self, entry_id: str) -> ConversationEntry:
        """Export one defensive entry after a copy-on-write mutation."""
        return self._entry(entry_id).model_copy(deep=True)

    def export(self) -> TreeExport:
        """Export a defensive persistence snapshot for compatibility."""
        return self.export_for_persistence()

    def ref_from_persisted_id(self, entry_id: str) -> EntryRef:
        """Resolve one raw persisted identifier at an adapter ingress."""
        if not isinstance(entry_id, str) or not any(
            entry.id == entry_id for entry in self._entries
        ):
            raise UnknownEntryError(
                "Persisted entry identifier is not in this session tree."
            )
        return EntryRef(self._scope, entry_id)

    def checkout(self, target: EntryRef) -> EntryRef:
        """Select an existing entry so the next append creates a branch."""
        entry_id = self._resolve_ref(target)
        self._leaf_id = entry_id
        return EntryRef(self._scope, entry_id)

    def reconcile(
        self,
        entries: Sequence[ConversationEntry],
        *,
        leaf_id: str | None = None,
    ) -> EntryRef | None:
        """Accept a branch by shared entry identity and select it atomically."""
        if self._legacy_message_reconciliation:
            return self.reconcile_legacy_import(entries, leaf_id=leaf_id)
        incoming, incoming_leaf = copy_and_validate(
            entries, leaf_id, assume_linear=False
        )
        if not incoming:
            return self.current
        validated, selected = reconcile_entries(
            self._entries,
            incoming,
            incoming_leaf,
        )
        self._entries = validated
        self._leaf_id = selected
        return self.current

    def reconcile_legacy_import(
        self,
        entries: Sequence[ConversationEntry],
        *,
        leaf_id: str | None = None,
    ) -> EntryRef | None:
        """Reconcile identity-free imported history by message equality."""
        incoming, incoming_leaf = copy_and_validate(
            entries, leaf_id, assume_linear=False
        )
        if not incoming:
            return self.current
        validated, selected = reconcile_legacy_entries_by_message(
            self._entries,
            self._leaf_id,
            incoming,
            incoming_leaf,
        )
        self._entries = validated
        self._leaf_id = selected
        return self.current

    # Append intents -------------------------------------------------------

    def append_message(
        self,
        message: Message,
        *,
        metadata: dict[str, object] | None = None,
    ) -> EntryRef:
        """Append one user, assistant, or tool message."""
        if not isinstance(message, Message):
            raise TypeError("append_message requires a Message value.")
        if message.role == "system":
            raise InvalidMessageError("System messages must use append_system_event().")
        return self._append_validated(
            kind_for_message(message), message, metadata=metadata
        )

    def append_tool_context(
        self,
        message: Message,
        *,
        metadata: dict[str, object] | None = None,
    ) -> EntryRef:
        """Append a provider-visible message injected by a tool."""
        if not isinstance(message, Message):
            raise TypeError("append_tool_context requires a Message value.")
        if message.role == "system":
            raise InvalidMessageError("Tool context cannot use role='system'.")
        return self._append_validated("tool_context", message, metadata=metadata)

    def append_system_event(
        self,
        message: Message,
        *,
        metadata: dict[str, object] | None = None,
    ) -> EntryRef:
        """Append a rendered skill or system activation event."""
        if not isinstance(message, Message) or message.role != "system":
            raise InvalidMessageError("A system event requires role='system'.")
        return self._append_entry("skill_event", message=message, metadata=metadata)

    def append_active_skills(
        self, skills: Sequence[ActiveSkill]
    ) -> tuple[EntryRef, ...]:
        """Append rendered activation events for the supplied active skills."""
        appended: list[EntryRef] = []
        for skill in skills:
            if not isinstance(skill, ActiveSkill):
                raise TypeError("append_active_skills requires ActiveSkill values.")
            activation_id = skill.activation_id or (
                f"legacy:{skill.name}:{skill.source_path}"
            )
            appended.append(
                self.append_system_event(
                    render_active_skill_message(skill),
                    metadata={
                        "skill_name": skill.name,
                        "skill_activation_id": activation_id,
                    },
                )
            )
        return tuple(appended)

    def append_control(
        self,
        metadata: dict[str, object],
        *,
        message: Message | None = None,
    ) -> EntryRef:
        """Append an audit-only control fact."""
        return self._append_entry("control", message=message, metadata=metadata)

    def append_compaction_attempt(
        self,
        metadata: dict[str, object],
        *,
        message: Message | None = None,
    ) -> EntryRef:
        """Append one compaction-attempt audit fact."""
        return self._append_entry(
            "compaction_summary", message=message, metadata=metadata
        )

    def append_snapshot(
        self, snapshot: MemorySnapshot, *, message: Message | None = None
    ) -> EntryRef:
        """Append one prepared memory snapshot."""
        if not isinstance(snapshot, MemorySnapshot):
            raise InvalidCheckpointError(
                "append_snapshot requires a MemorySnapshot value."
            )
        return self._append_entry(
            "memory_snapshot", message=message, metadata=snapshot.model_dump()
        )

    def append_branch_summary(
        self,
        message: Message,
        *,
        metadata: dict[str, object] | None = None,
    ) -> EntryRef:
        """Append a branch summary."""
        if message.role != "assistant":
            raise InvalidMessageError("A branch summary requires role='assistant'.")
        return self._append_entry("branch_summary", message=message, metadata=metadata)

    def append_checkpoint(
        self,
        summary_text: str,
        *,
        retained_messages: Sequence[Message] = (),
        mid_turn: bool = False,
        reason: CompactionReason = "manual",
        boundary: CompactionBoundary = "user",
        input_tokens: int | None = None,
        total_tokens: int | None = None,
        metadata: dict[str, object] | None = None,
    ) -> EntryRef:
        """Atomically append a summary marker and checkpoint."""
        if self._leaf_id is None:
            raise InvalidCheckpointError(
                "A checkpoint requires at least one covered entry."
            )
        snapshot = checkpoint_snapshot(
            self._entries,
            active_path(self._entries, self._leaf_id),
            summary_text,
            retained_messages=retained_messages,
            mid_turn=mid_turn,
            reason=reason,
            boundary=boundary,
            input_tokens=input_tokens,
            total_tokens=total_tokens,
            metadata=metadata,
        )
        summary = new_entry("compaction_summary", parent_id=self._leaf_id)
        checkpoint = new_entry(
            "memory_snapshot",
            parent_id=summary.id,
            metadata=snapshot.model_dump(),
        )
        self._entries.extend((summary, checkpoint))
        self._leaf_id = checkpoint.id
        return EntryRef(self._scope, checkpoint.id)

    def append_interrupted_turn(
        self,
        *,
        user_message: Message | None,
        notice: str,
    ) -> tuple[EntryRef, ...]:
        """Append the accepted user input and its interrupted continuation."""
        appended: list[EntryRef] = []
        if user_message is not None:
            if user_message.role != "user":
                raise InvalidMessageError(
                    "An interrupted turn requires a user message."
                )
            validate_role_tool_fields(user_message)
            appended.append(self._append_entry("user", message=user_message))
        appended.append(
            self._append_entry(
                "control",
                message=Message.system(
                    INTERRUPTED_RESPONSE_NOTE
                    if notice == INTERRUPTED_TURN_NOTICE
                    else notice
                ),
            )
        )
        return tuple(appended)

    def _append_validated(
        self,
        kind: ConversationEntryKind,
        message: Message,
        *,
        metadata: dict[str, object] | None,
    ) -> EntryRef:
        validate_role_tool_fields(message)
        validate_tool_sequence(active_path(self._entries, self._leaf_id), message)
        merged_metadata = message_metadata(message)
        if metadata:
            merged_metadata.update(metadata)
        return self._append_entry(kind, message=message, metadata=merged_metadata)

    def _append_imported_message(self, message: Message) -> EntryRef:
        return self._append_entry(
            kind_for_message(message),
            message=message,
            metadata=message_metadata(message),
        )

    def _append_entry(
        self,
        kind: ConversationEntryKind,
        *,
        message: Message | None = None,
        metadata: dict[str, object] | None = None,
    ) -> EntryRef:
        entry = new_entry(
            kind, parent_id=self._leaf_id, message=message, metadata=metadata
        )
        self._entries.append(entry)
        self._leaf_id = entry.id
        return EntryRef(self._scope, entry.id)

    # Navigation intents ---------------------------------------------------

    def preview_navigation(
        self,
        target: EntryRef,
        *,
        include_abandoned: bool = True,
    ) -> NavigationPreview:
        """Describe editor and abandoned-branch effects without mutation."""
        target_id = self._resolve_ref(target)
        abandoned = (
            tuple(
                branch_view(entry, self._scope)
                for entry in abandoned_entries(self._entries, self._leaf_id, target_id)
            )
            if include_abandoned
            else ()
        )
        return NavigationPreview(
            target=target,
            current=target_id == self._leaf_id,
            editor_text=editor_text(self._entry(target_id)),
            abandoned=abandoned,
        )

    def navigate(
        self,
        target: EntryRef,
        *,
        branch_summary: str | None = None,
    ) -> NavigationOutcome:
        """Select a point, with before-user editing and optional handoff."""
        preview = self.preview_navigation(target, include_abandoned=False)
        target_id = self._resolve_ref(target)
        if preview.current:
            return NavigationOutcome(self.current, None, False)
        selected = self._entry(target_id)
        old_leaf_id = self._leaf_id
        self._leaf_id = (
            selected.parent_id if preview.editor_text is not None else target_id
        )
        normalized_summary = (branch_summary or "").strip()
        if normalized_summary:
            self._append_entry(
                "branch_summary",
                message=Message.user(
                    f"Branch summary from the path you left:\n\n{normalized_summary}"
                ),
                metadata={
                    "from_leaf_id": old_leaf_id,
                    "target_id": target_id,
                    "summary": normalized_summary,
                },
            )
        return NavigationOutcome(
            self.current,
            preview.editor_text,
            bool(normalized_summary),
        )

    def set_label(self, target: EntryRef, label: str | None) -> None:
        """Set or clear one normalized selector label."""
        entry_id = self._resolve_ref(target)
        normalized = " ".join((label or "").split()).strip()
        index, entry = next(
            (index, item)
            for index, item in enumerate(self._entries)
            if item.id == entry_id
        )
        metadata = dict(entry.metadata)
        if normalized:
            metadata["label"] = normalized
        else:
            metadata.pop("label", None)
        self._entries[index] = entry.model_copy(
            update={"metadata": metadata},
            deep=True,
        )

    def _entry(self, entry_id: str) -> ConversationEntry:
        return next(entry for entry in self._entries if entry.id == entry_id)

    # Projections ----------------------------------------------------------

    @overload
    def project(self, spec: RuntimeProjection) -> RuntimeView: ...

    @overload
    def project(self, spec: ProviderProjection) -> ProviderView: ...

    @overload
    def project(self, spec: ScrollbackProjection) -> ScrollbackView: ...

    @overload
    def project(self, spec: AuditProjection) -> AuditView: ...

    @overload
    def project(self, spec: ConversationProjection) -> ConversationView: ...

    def project(
        self,
        spec: RuntimeProjection
        | ProviderProjection
        | ScrollbackProjection
        | AuditProjection
        | ConversationProjection,
    ) -> RuntimeView | ProviderView | ScrollbackView | AuditView | ConversationView:
        """Build one immutable typed projection from the current tree."""
        match spec:
            case RuntimeProjection():
                return runtime_view(self._entries, self._leaf_id, self._scope)
            case ProviderProjection():
                return provider_view(self._entries, self._leaf_id)
            case ScrollbackProjection(limit=limit):
                return scrollback_view(self._entries, self._leaf_id, limit=limit)
            case AuditProjection():
                return audit_view(self._entries, self._leaf_id, self._scope)
            case ConversationProjection():
                return conversation_view(self._entries, self._leaf_id)
            case _ as unreachable:
                assert_never(unreachable)

    def _resolve_ref(self, target: EntryRef) -> str:
        entry_id = (
            target.entry_id_in(self._scope) if isinstance(target, EntryRef) else None
        )
        if entry_id is None:
            raise ForeignEntryError(
                "Entry reference belongs to a different session tree."
            )
        if not any(entry.id == entry_id for entry in self._entries):
            raise UnknownEntryError("Entry reference is not in this session tree.")
        return entry_id
