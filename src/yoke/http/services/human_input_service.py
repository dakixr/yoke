"""Process-local human-input requests shared by workers and HTTP clients."""

from __future__ import annotations

import logging
import secrets
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Event, Lock
from typing import Literal

from pydantic import BaseModel

from yoke.http.errors import ApiError, session_not_found
from yoke.http.models.human_input import (
    PermissionRequestInfo,
    PermissionResolution,
    QuestionRequestInfo,
    QuestionResolution,
    ResolvedBy,
)
from yoke.http.services.event_broker import EventService
from yoke.http.services.human_input_state import (
    Consumed,
    Expired,
    Pending,
    RequestEvent,
    RequestState,
    next_request_state,
    phase_of,
    resolution_of,
)
from yoke.session import SessionRecord, SessionStore

LOGGER = logging.getLogger(__name__)
MAX_CONSUMED_REQUESTS = 64


@dataclass(slots=True)
class _Request[InfoT: (PermissionRequestInfo, QuestionRequestInfo), ResT: BaseModel]:
    info: InfoT
    event: Event = field(default_factory=Event)
    state: RequestState[ResT] = field(default_factory=Pending)


class _RequestChannel[
    InfoT: (PermissionRequestInfo, QuestionRequestInfo),
    ResT: (PermissionResolution, QuestionResolution),
]:
    """Thread-safe lifecycle table for one human-input request family."""

    def __init__(
        self,
        *,
        lock: Lock,
        events: EventService,
        kind: str,
        not_found: tuple[str, str],
        requested_event: str,
        resolved_event: str,
        cancel_resolution: Callable[[str, ResolvedBy], ResT],
    ) -> None:
        self._lock = lock
        self._events = events
        self._kind = kind
        self._not_found = not_found
        self._requested_event = requested_event
        self._resolved_event = resolved_event
        self._cancel_resolution = cancel_resolution
        self._requests: dict[str, _Request[InfoT, ResT]] = {}
        self._consumed: deque[str] = deque()

    def create(self, record: SessionRecord, info: InfoT) -> InfoT:
        with self._lock:
            self._requests[info.id] = _Request(
                info=info,
                state=next_request_state(None, RequestEvent.CREATE),
            )
        self._events.live(
            self._requested_event,
            info.model_dump(mode="json", by_alias=True),
            session_id=record.id,
            location=record.root,
        )
        return info.model_copy(deep=True)

    def pending(self, session_id: str) -> list[InfoT]:
        with self._lock:
            return [
                request.info.model_copy(deep=True)
                for request in self._requests.values()
                if request.info.session_id == session_id
                and isinstance(request.state, Pending)
            ]

    def answer(
        self,
        record: SessionRecord,
        request_id: str,
        resolution: ResT,
        *,
        validate: Callable[[InfoT], None] | None = None,
    ) -> ResT:
        with self._lock:
            request = self._require(record.id, request_id)
            if not isinstance(request.state, Pending):
                raise _already_resolved(request.state)
            if validate is not None:
                validate(request.info)
            request.state = next_request_state(
                request.state,
                RequestEvent.ANSWER,
                value=resolution,
                by=ResolvedBy.USER,
            )
            request.event.set()
        self._publish(record.id, record.root, resolution)
        return resolution.model_copy(deep=True)

    def cancel(
        self,
        record: SessionRecord,
        request_id: str,
        *,
        by: ResolvedBy,
    ) -> ResT | None:
        resolution = self._cancel_resolution(request_id, by)
        with self._lock:
            request = self._require(record.id, request_id)
            if not isinstance(request.state, Pending):
                return resolution_of(request.state)
            request.state = next_request_state(
                request.state,
                RequestEvent.CANCEL,
                value=resolution,
                by=by,
            )
            request.event.set()
        self._publish(record.id, record.root, resolution)
        return resolution

    def cancel_session_unlocked(self, session_id: str) -> list[ResT]:
        resolutions: list[ResT] = []
        for request in self._requests.values():
            if request.info.session_id != session_id or not isinstance(
                request.state, Pending
            ):
                continue
            resolution = self._cancel_resolution(
                request.info.id, ResolvedBy.SESSION_CLOSED
            )
            request.state = next_request_state(
                request.state,
                RequestEvent.CANCEL,
                value=resolution,
                by=ResolvedBy.SESSION_CLOSED,
            )
            request.event.set()
            resolutions.append(resolution)
        return resolutions

    def publish_all(
        self, session_id: str, location: str | None, resolutions: list[ResT]
    ) -> None:
        for resolution in resolutions:
            self._publish(session_id, location, resolution)

    def wait(self, request_id: str, timeout_seconds: float | None = None) -> ResT:
        with self._lock:
            request = self._requests.get(request_id)
            if request is None:
                raise KeyError(request_id)
            pending = isinstance(request.state, Pending)
        if pending and not request.event.wait(timeout_seconds):
            raise TimeoutError(request_id)
        with self._lock:
            state = request.state
            if isinstance(state, (Expired, Consumed)):
                raise KeyError(request_id)
            resolution = resolution_of(state)
            if resolution is None:
                raise RuntimeError("Request signaled without a resolution.")
            request.state = next_request_state(state, RequestEvent.CONSUME)
            self._consumed.append(request_id)
            while len(self._consumed) > MAX_CONSUMED_REQUESTS:
                self._requests.pop(self._consumed.popleft(), None)
        return resolution.model_copy(deep=True)

    def _require(self, session_id: str, request_id: str) -> _Request[InfoT, ResT]:
        request = self._requests.get(request_id)
        if request is None or request.info.session_id != session_id:
            raise ApiError(404, *self._not_found)
        return request

    def _publish(self, session_id: str, location: str | None, resolution: ResT) -> None:
        LOGGER.debug(
            "human_input=%s id=%s by=%s",
            self._kind,
            resolution.request_id,
            resolution.by,
        )
        self._events.live(
            self._resolved_event,
            resolution.model_dump(mode="json", by_alias=True),
            session_id=session_id,
            location=location,
        )


def _already_resolved[ResT: BaseModel](state: RequestState[ResT]) -> ApiError:
    details: dict[str, object] = {"phase": phase_of(state).value}
    resolution = resolution_of(state)
    if resolution is not None:
        details["resolution"] = resolution.model_dump(mode="json", by_alias=True)
    return ApiError(409, "already_resolved", "Request was already resolved.", details)


class HumanInputService:
    """Coordinate human replies without coupling workers to terminal input."""

    def __init__(self, store: SessionStore, events: EventService) -> None:
        self.store = store
        self.events = events
        self._lock = Lock()
        self._permissions = _RequestChannel[
            PermissionRequestInfo, PermissionResolution
        ](
            lock=self._lock,
            events=events,
            kind="permission",
            not_found=("permission_not_found", "Permission request was not found."),
            requested_event="session.permission.requested",
            resolved_event="session.permission.resolved",
            cancel_resolution=lambda request_id, by: PermissionResolution(
                request_id=request_id, reply="deny", by=by
            ),
        )
        self._questions = _RequestChannel[QuestionRequestInfo, QuestionResolution](
            lock=self._lock,
            events=events,
            kind="question",
            not_found=("question_not_found", "Question request was not found."),
            requested_event="session.question.requested",
            resolved_event="session.question.resolved",
            cancel_resolution=lambda request_id, by: QuestionResolution(
                request_id=request_id, rejected=True, by=by
            ),
        )

    def create_permission(
        self,
        session_id: str,
        *,
        permission: str,
        message: str,
        tool_call: dict[str, object] | None = None,
    ) -> PermissionRequestInfo:
        record = self._require_session(session_id)
        info = PermissionRequestInfo(
            id=f"req_{secrets.token_hex(12)}",
            session_id=session_id,
            permission=permission,
            message=message,
            created_at=datetime.now(UTC).isoformat(),
            tool_call=tool_call,
        )
        return self._permissions.create(record, info)

    def permissions(self, session_id: str) -> list[PermissionRequestInfo]:
        self._require_session(session_id)
        return self._permissions.pending(session_id)

    def reply_permission(
        self,
        session_id: str,
        request_id: str,
        *,
        reply: Literal["allow", "deny"],
        message: str | None = None,
    ) -> PermissionResolution:
        record = self._require_session(session_id)
        if reply not in {"allow", "deny"}:
            raise ApiError(400, "invalid_permission_reply", "Invalid permission reply.")
        resolution = PermissionResolution(
            request_id=request_id, reply=reply, message=message, by=ResolvedBy.USER
        )
        return self._permissions.answer(record, request_id, resolution)

    def cancel_permission(
        self, session_id: str, request_id: str, *, by: ResolvedBy
    ) -> PermissionResolution | None:
        """Release a waiter when its turn stops. Repeat calls are idempotent."""
        return self._permissions.cancel(
            self._require_session(session_id), request_id, by=by
        )

    def wait_permission(
        self, request_id: str, timeout_seconds: float | None = None
    ) -> PermissionResolution:
        return self._permissions.wait(request_id, timeout_seconds)

    def create_question(
        self,
        session_id: str,
        *,
        question: str,
        options: list[str] | None = None,
        multiple: bool = False,
    ) -> QuestionRequestInfo:
        record = self._require_session(session_id)
        info = QuestionRequestInfo(
            id=f"req_{secrets.token_hex(12)}",
            session_id=session_id,
            question=question,
            options=list(options or []),
            multiple=multiple,
            created_at=datetime.now(UTC).isoformat(),
        )
        return self._questions.create(record, info)

    def questions(self, session_id: str) -> list[QuestionRequestInfo]:
        self._require_session(session_id)
        return self._questions.pending(session_id)

    def reply_question(
        self, session_id: str, request_id: str, *, answers: list[str]
    ) -> QuestionResolution:
        if not answers:
            raise ApiError(
                400, "empty_question_reply", "Question reply cannot be empty."
            )
        return self._answer_question(
            session_id, request_id, answers=answers, rejected=False
        )

    def reject_question(self, session_id: str, request_id: str) -> QuestionResolution:
        return self._answer_question(session_id, request_id, answers=[], rejected=True)

    def cancel_question(
        self, session_id: str, request_id: str, *, by: ResolvedBy
    ) -> QuestionResolution | None:
        """Release a waiter when its turn stops. Repeat calls are idempotent."""
        return self._questions.cancel(
            self._require_session(session_id), request_id, by=by
        )

    def wait_question(
        self, request_id: str, timeout_seconds: float | None = None
    ) -> QuestionResolution:
        return self._questions.wait(request_id, timeout_seconds)

    def cancel_session(self, session_id: str) -> int:
        """Cancel every pending request when a client session goes away."""
        record = self._require_session(session_id)
        with self._lock:
            permissions = self._permissions.cancel_session_unlocked(session_id)
            questions = self._questions.cancel_session_unlocked(session_id)
        self._permissions.publish_all(session_id, record.root, permissions)
        self._questions.publish_all(session_id, record.root, questions)
        return len(permissions) + len(questions)

    def _answer_question(
        self,
        session_id: str,
        request_id: str,
        *,
        answers: list[str],
        rejected: bool,
    ) -> QuestionResolution:
        record = self._require_session(session_id)
        resolution = QuestionResolution(
            request_id=request_id,
            answers=list(answers),
            rejected=rejected,
            by=ResolvedBy.USER,
        )
        validate = (
            None
            if rejected
            else lambda info: self._validate_question_answers(info, answers)
        )
        return self._questions.answer(record, request_id, resolution, validate=validate)

    @staticmethod
    def _validate_question_answers(
        info: QuestionRequestInfo, answers: list[str]
    ) -> None:
        if not info.multiple and len(answers) != 1:
            raise ApiError(
                400,
                "invalid_question_reply",
                "This question accepts exactly one answer.",
            )
        if info.options:
            invalid = [answer for answer in answers if answer not in info.options]
            if invalid:
                raise ApiError(
                    400,
                    "invalid_question_reply",
                    "Question reply contains an unsupported answer.",
                    {"invalidAnswers": invalid},
                )

    def _require_session(self, session_id: str) -> SessionRecord:
        record = self.store.summary_record(session_id)
        if record is None:
            raise session_not_found()
        return record
