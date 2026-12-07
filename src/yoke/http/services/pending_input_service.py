"""Durable prompt admission and atomic pending-queue edits."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Literal, assert_never

from yoke.http.errors import ApiError, session_not_found
from yoke.http.models.prompt import (
    PromptAdmissionReceipt,
    PromptAdmissionRequest,
    PromptInput,
    QueueData,
    QueueDeliveryOperation,
    QueueMoveAfterOperation,
    QueueMoveBeforeOperation,
    QueueMoveToStartOperation,
    QueueOperation,
    QueuePatchRequest,
    QueuePausedOperation,
    QueueRemoveOperation,
    QueueUpdateOperation,
)
from yoke.http.runtime.prompt_input import validate_prompt
from yoke.http.services.event_broker import EventService
from yoke.http.services.input_service import InputService
from yoke.http.services.prompt_queue import (
    apply_operation as _apply_operation,
)
from yoke.http.services.prompt_queue import (
    next_eligible_index as _next_eligible_index,
)
from yoke.http.services.prompt_queue import (
    prompt_from_admission as _prompt_from_admission,
)
from yoke.http.services.prompt_queue import (
    queue_data as _queue_data,
)
from yoke.http.services.upload_service import UploadService
from yoke.session import SessionRecord, SessionStore
from yoke.session.admissions import AdmissionRecord, AdmissionSnapshot, AdmissionStore
from yoke.session.input_lifecycle import InputLifecycle
from yoke.session.input_phase import (
    InputEvent,
    InputPhase,
    PauseCause,
    Paused,
    Promoted,
    Queued,
    Removed,
    Settled,
)
from yoke.session.queue import (
    PersistedPendingInput,
    PersistedPromptQueue,
    PromptQueueTransaction,
    prompt_queue_transaction,
)
from yoke.session.workspace import (
    WorkspaceBusy,
    inspect_workspace,
    workspace_lease,
)
from yoke.session.workspace_inputs import reconcile_workspace_inputs


class PendingInputService:
    """Serialize prompt admission and queue mutations for each session."""

    def __init__(
        self,
        store: SessionStore,
        admissions: AdmissionStore,
        events: EventService,
        uploads: UploadService,
    ) -> None:
        from yoke.http.services.prompt_admission import PromptAdmissionService

        self.admit = PromptAdmissionService(store, admissions, events, uploads).admit
        self.store = store
        self.admissions = admissions
        self.events = events
        self.uploads = uploads
        self.lifecycle = InputLifecycle(admissions, events)
        self.control = InputService(store, admissions, events, self.lifecycle)
        self.hold_stranded = self.control.hold_stranded
        self.set_hold = self.control.set_hold
        self.get_input = self.control.get_input
        self.receipt = self.control.receipt
        self.start_input = self.control.start
        self.recover = self.control.recover

    def queue(self, session_id: str) -> QueueData:
        record = self._require_session(session_id)
        if not inspect_workspace(record.root).available:
            try:
                with workspace_lease(self.store, session_id, exclusive=True):
                    return self._queue_snapshot(session_id, orphaned=True)
            except WorkspaceBusy:
                pass  # A live worker may still own its promoted input.
        return self._queue_snapshot(session_id)

    def _queue_snapshot(self, session_id: str, *, orphaned: bool = False) -> QueueData:
        with prompt_queue_transaction(self.store.directory, session_id) as transaction:
            reconcile_workspace_inputs(
                self.admissions,
                session_id,
                transaction,
                orphaned=orphaned,
                events=self.events,
            )
            return _queue_data(transaction.snapshot)

    def patch_queue(
        self,
        session_id: str,
        request: QueuePatchRequest,
        *,
        admit: Callable[[PromptAdmissionRequest], PromptAdmissionReceipt] | None = None,
    ) -> QueueData:
        record = self._require_session(session_id)
        with prompt_queue_transaction(self.store.directory, session_id) as transaction:
            reconcile_workspace_inputs(
                self.admissions, session_id, transaction, events=self.events
            )
            queue = transaction.snapshot
            if queue.revision != request.expected_revision:
                raise ApiError(
                    409,
                    "queue_revision_conflict",
                    f"Queue changed since revision {request.expected_revision}.",
                    {
                        "expectedRevision": request.expected_revision,
                        "actualRevision": queue.revision,
                    },
                )
            for admission in request.admissions:
                if admit is None:
                    self.admit(session_id, admission, publish_queue=False)
                else:
                    admit(admission)
            if request.admissions:
                with prompt_queue_transaction(
                    self.store.directory, session_id
                ) as fresh:
                    queue = fresh.snapshot
                    transaction.snapshot = queue
            admissions = self.admissions.load(session_id)
            prompts = [item.model_copy(deep=True) for item in queue.prompts]
            prior_attachments = {
                attachment.uri: (attachment.name, attachment.mime)
                for admission in admissions.records.values()
                if admission.state == "admitted"
                for attachment in admission.attachments
            }
            if request.resume:
                queue.held_reason = None
            edited_ids, removed_ids, prompts, admissions = self._apply_queue_operations(
                session_id,
                transaction,
                queue,
                prompts,
                admissions,
                request.operations,
            )
            for prompt in prompts:
                for attachment in prompt.attachments:
                    self.uploads.pin(
                        attachment["uri"],
                        session_id=session_id,
                        name=attachment["name"],
                        mime=attachment["mime"],
                    )
            queue.prompts = prompts
            if request.pending_images is not None:
                queue.pending_images = list(request.pending_images)
            queue.revision += 1
            transaction.commit()
            self.lifecycle.reindex(transaction, session_id)
            self._cleanup_unreferenced_uploads(
                session_id, prior_attachments, admissions.records
            )
            self._publish_queue_patch_events(
                session_id,
                record.root,
                admissions.records,
                edited_ids=edited_ids,
                removed_ids=removed_ids,
                revision=queue.revision,
                operation_count=len(request.operations),
            )
            return _queue_data(queue)

    def _apply_queue_operations(
        self,
        session_id: str,
        transaction: PromptQueueTransaction,
        queue: PersistedPromptQueue,
        prompts: list[PersistedPendingInput],
        admissions: AdmissionSnapshot,
        operations: Sequence[QueueOperation],
    ) -> tuple[set[str], set[str], list[PersistedPendingInput], AdmissionSnapshot]:
        edited_ids: set[str] = set()
        removed_ids: set[str] = set()
        for operation in operations:
            match operation:
                case QueueUpdateOperation(id=op_id, prompt=prompt):
                    self._validate_prompt(session_id, prompt)
                    edited_ids.add(op_id)
                case QueueDeliveryOperation(id=op_id):
                    edited_ids.add(op_id)
                case QueueRemoveOperation(id=op_id):
                    removed_ids.add(op_id)
                case (
                    QueuePausedOperation()
                    | QueueMoveBeforeOperation()
                    | QueueMoveAfterOperation()
                    | QueueMoveToStartOperation()
                ):
                    pass
                case _ as unreachable:
                    assert_never(unreachable)
            _apply_operation(prompts, admissions.records, operation)
            current = admissions.records[operation.id]
            event, target = _queue_operation_transition(operation, current, prompts)
            self.lifecycle.apply(transaction, session_id, current, event, target)
            prompts = list(queue.prompts)
            admissions = self.admissions.load(session_id)
        return edited_ids, removed_ids, prompts, admissions

    def _cleanup_unreferenced_uploads(
        self,
        session_id: str,
        prior_attachments: dict[str, tuple[str, str]],
        records: dict[str, AdmissionRecord],
    ) -> None:
        retained_uris = {
            attachment.uri
            for admission in records.values()
            if admission.state != "removed"
            for attachment in admission.attachments
        }
        for uri in prior_attachments.keys() - retained_uris:
            self.uploads.delete_bound_upload(uri, session_id=session_id)

    def _publish_queue_patch_events(
        self,
        session_id: str,
        location: str | None,
        records: dict[str, AdmissionRecord],
        *,
        edited_ids: set[str],
        removed_ids: set[str],
        revision: int,
        operation_count: int,
    ) -> None:
        for input_id in sorted(edited_ids - removed_ids):
            admission = records.get(input_id)
            if admission is None:
                continue
            self.events.durable(
                session_id,
                "session.prompt.edited",
                {
                    "inputID": input_id,
                    "delivery": admission.delivery,
                    "prompt": _prompt_from_admission(admission).model_dump(
                        mode="json", by_alias=True
                    ),
                },
                location=location,
            )
        for input_id in sorted(removed_ids):
            self.events.durable(
                session_id,
                "session.prompt.removed",
                {"inputID": input_id},
                location=location,
            )
        self.events.durable(
            session_id,
            "session.queue.updated",
            {"revision": revision, "operations": operation_count},
            location=location,
        )

    def pop_next(self, session_id: str, *, allow_queue: bool) -> AdmissionRecord | None:
        """Atomically promote the next eligible input for one runtime drain."""
        record = self._require_session(session_id)
        with prompt_queue_transaction(self.store.directory, session_id) as transaction:
            reconcile_workspace_inputs(
                self.admissions, session_id, transaction, events=self.events
            )
            queue = transaction.snapshot
            if queue.held_reason is not None:
                return None
            index = _next_eligible_index(queue.prompts, allow_queue=allow_queue)
            if index is None:
                return None
            pending = queue.prompts.pop(index)
            admissions = self.admissions.load(session_id)
            admission = admissions.records.get(pending.id)
            if admission is None or admission.state != "admitted":
                queue.revision += 1
                transaction.commit()
                return None
            promoted = self.events.durable(
                session_id,
                "session.prompt.promoted",
                {"inputID": admission.id, "delivery": admission.delivery},
                location=record.root,
            )
            seq = promoted.durable.seq if promoted.durable is not None else 0
            queue.revision += 1
            self.lifecycle.apply(
                transaction,
                session_id,
                admission,
                InputEvent.PROMOTE,
                Promoted(seq, index),
                replacing=not allow_queue,
            )
            self.lifecycle.reindex(transaction, session_id)
            self.events.durable(
                session_id,
                "session.queue.updated",
                {"revision": queue.revision},
                location=record.root,
            )
            return admission.model_copy(deep=True)

    def unsettled_promoted(self, session_id: str) -> AdmissionRecord | None:
        """Return the oldest promoted input that has no terminal runtime outcome."""
        self._require_session(session_id)
        with prompt_queue_transaction(self.store.directory, session_id) as transaction:
            reconcile_workspace_inputs(
                self.admissions, session_id, transaction, events=self.events
            )
            admissions = self.admissions.load(session_id)
            promoted = [
                item
                for item in admissions.records.values()
                if item.state == "promoted" and not item.settled
            ]
            if not promoted:
                return None
            promoted.sort(
                key=lambda item: (
                    item.promoted_seq if item.promoted_seq is not None else 2**63,
                    item.admitted_seq,
                )
            )
            return promoted[0].model_copy(deep=True)

    def settle(
        self,
        session_id: str,
        input_id: str,
        *,
        outcome: Literal["completed", "stopped", "failed", "recovered"],
    ) -> None:
        """Mark one promoted input as having reached a terminal runtime boundary."""
        record = self._require_session(session_id)
        with prompt_queue_transaction(self.store.directory, session_id) as transaction:
            admissions = self.admissions.load(session_id)
            admission = admissions.records.get(input_id)
            if admission is None:
                raise ApiError(404, "input_not_found", "Input was not found.")
            if admission.state != "promoted":
                raise ApiError(
                    409,
                    "input_not_promoted",
                    "Only promoted inputs can be settled.",
                )
            if admission.settled:
                return
            self.lifecycle.apply(
                transaction,
                session_id,
                admission,
                InputEvent.RECOVER_SETTLE
                if outcome == "recovered"
                else InputEvent.SETTLE,
                Settled(outcome, datetime.now(UTC).isoformat()),
            )
            self.events.durable(
                session_id,
                "session.prompt.settled",
                {"inputID": input_id, "outcome": outcome},
                location=record.root,
            )

    def _require_session(self, session_id: str) -> SessionRecord:
        record = self.store.summary_record(session_id)
        if record is None:
            raise session_not_found()
        return record

    def _validate_prompt(self, session_id: str, prompt: PromptInput) -> None:
        validate_prompt(self, session_id, prompt)


def _queue_operation_transition(
    operation: QueueOperation,
    current: AdmissionRecord,
    prompts: Sequence[PersistedPendingInput],
) -> tuple[InputEvent, InputPhase]:
    match operation:
        case QueueRemoveOperation():
            return InputEvent.REMOVE, Removed()
        case QueuePausedOperation(paused=paused):
            position = next(
                i for i, item in enumerate(prompts) if item.id == operation.id
            )
            target: InputPhase = (
                Paused(position, PauseCause.USER) if paused else Queued(position)
            )
            if isinstance(current.phase, type(target)):
                return InputEvent.EDIT, current.phase
            return (InputEvent.PAUSE if paused else InputEvent.RESUME), target
        case (
            QueueMoveBeforeOperation()
            | QueueMoveAfterOperation()
            | QueueMoveToStartOperation()
        ):
            position = next(
                i for i, item in enumerate(prompts) if item.id == operation.id
            )
            target = (
                Paused(position, current.phase.cause)
                if isinstance(current.phase, Paused)
                else Queued(position)
            )
            return InputEvent.MOVE, target
        case QueueUpdateOperation() | QueueDeliveryOperation():
            position = next(
                i for i, item in enumerate(prompts) if item.id == operation.id
            )
            target = (
                Paused(position, current.phase.cause)
                if isinstance(current.phase, Paused)
                else Queued(position)
            )
            return InputEvent.EDIT, target
        case _ as unreachable:
            assert_never(unreachable)
