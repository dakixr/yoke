"""Pure admission identity, queue editing, and HTTP projections."""

from __future__ import annotations

import hashlib
import json
from typing import assert_never

from yoke.http.errors import ApiError
from yoke.http.models.prompt import (
    PromptAdmissionReceipt,
    PromptAttachment,
    PromptInput,
    QueueData,
    QueueDeliveryOperation,
    QueueHold,
    QueueItem,
    QueueMoveAfterOperation,
    QueueMoveBeforeOperation,
    QueueMoveToStartOperation,
    QueueOperation,
    QueuePausedOperation,
    QueueRemoveOperation,
    QueueUpdateOperation,
)
from yoke.session.admissions import AdmissionAttachment, AdmissionRecord
from yoke.session.input_phase import PauseCause
from yoke.session.queue import (
    PersistedPendingInput,
    PersistedPromptQueue,
    move_queue_item,
)
from yoke.session.queue import next_eligible_index as next_eligible_index


def fingerprint(session_id: str, prompt: PromptInput, delivery: str) -> str:
    payload = prompt.model_dump(mode="json", by_alias=True)
    if not prompt.continuation:
        payload.pop("continuation")  # Preserve identities admitted before this field.
    raw = json.dumps(
        {
            "sessionID": session_id,
            "prompt": payload,
            "delivery": delivery,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def legacy_fingerprint(session_id: str, prompt: str, delivery: str) -> str:
    raw = json.dumps(
        {"sessionID": session_id, "prompt": prompt, "delivery": delivery},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def receipt(record: AdmissionRecord) -> PromptAdmissionReceipt:
    return PromptAdmissionReceipt(
        id=record.id,
        session_id=record.session_id,
        prompt=prompt_from_admission(record),
        delivery=record.delivery,
        phase=record.phase.kind,
        admitted_seq=record.admitted_seq,
        promoted_seq=record.promoted_seq,
        time_created=record.time_created,
    )


def prompt_from_admission(record: AdmissionRecord) -> PromptInput:
    return PromptInput(
        text=record.prompt,
        continuation=record.continuation,
        skill=record.skill,
        attachments=[
            PromptAttachment(
                uri=item.uri,
                name=item.name,
                mime=item.mime,
                image_projection=item.image_projection,
            )
            for item in record.attachments
        ],
    )


def queue_data(queue: PersistedPromptQueue) -> QueueData:
    return QueueData(
        revision=queue.revision,
        held=QueueHold(reason=queue.held_reason) if queue.held_reason else None,
        input_revision=queue.input_revision,
        pending_images=list(queue.pending_images),
        items=[
            QueueItem(
                id=item.id,
                prompt=PromptInput(
                    text=item.prompt,
                    continuation=item.continuation,
                    skill=item.skill,
                    attachments=[
                        PromptAttachment.model_validate(value)
                        for value in item.attachments
                    ],
                ),
                delivery="steer" if item.kind == "steering" else "queue",
                paused=item.paused,
                pause_cause=item.pause_cause
                or (PauseCause.USER if item.paused else None),
                created_at=item.created_at,
            )
            for item in queue.prompts
        ],
    )


def _item_index(items: list[PersistedPendingInput], input_id: str) -> int:
    for index, item in enumerate(items):
        if item.id == input_id:
            return index
    raise ApiError(404, "queue_item_not_found", "Queue item was not found.")


def apply_operation(
    items: list[PersistedPendingInput],
    admissions: dict[str, AdmissionRecord],
    operation: QueueOperation,
) -> None:
    index = _item_index(items, operation.id)
    item = items[index]
    admission = admissions.get(item.id)
    if admission is None or admission.state != "admitted":
        raise ApiError(
            409, "queue_item_not_editable", "Queue item is no longer editable."
        )
    match operation:
        case QueueUpdateOperation(prompt=prompt):
            item.prompt = prompt.text
            item.continuation = prompt.continuation
            item.skill = prompt.skill
            item.attachments = [
                attachment.model_dump(exclude={"type"})
                for attachment in prompt.attachments
            ]
            admission.prompt = prompt.text
            admission.continuation = prompt.continuation
            admission.skill = prompt.skill
            admission.attachments = [
                AdmissionAttachment(
                    uri=attachment.uri,
                    name=attachment.name,
                    mime=attachment.mime,
                    image_projection=attachment.image_projection,
                )
                for attachment in prompt.attachments
            ]
            admission.fingerprint = fingerprint(
                admission.session_id, prompt, admission.delivery
            )
        case QueueDeliveryOperation(delivery=delivery):
            item.kind = "steering" if delivery == "steer" else "queued"
            admission.delivery = delivery
            admission.fingerprint = fingerprint(
                admission.session_id, prompt_from_admission(admission), delivery
            )
        case QueuePausedOperation(paused=paused):
            item.paused = paused
        case QueueRemoveOperation():
            items.pop(index)
        case QueueMoveToStartOperation():
            move_queue_item(items, index, 0)
        case QueueMoveBeforeOperation(before_id=before_id):
            move_queue_item(items, index, _item_index(items, before_id))
        case QueueMoveAfterOperation(after_id=after_id):
            move_queue_item(items, index, _item_index(items, after_id), after=True)
        case _ as unreachable:
            assert_never(unreachable)
