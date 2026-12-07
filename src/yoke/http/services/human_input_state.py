"""Explicit lifecycle of one permission or question request."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import assert_never

from yoke.http.models.human_input import ResolvedBy


class RequestEvent(StrEnum):
    """Inputs that can move a request."""

    CREATE = "create"
    ANSWER = "answer"
    CANCEL = "cancel"
    EXPIRE = "expire"
    CONSUME = "consume"


class RequestPhase(StrEnum):
    """Wire-visible phase used in conflict details and tests."""

    PENDING = "pending"
    ANSWERED = "answered"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    CONSUMED = "consumed"


@dataclass(frozen=True, slots=True)
class Pending:
    """A worker waits and no outcome is recorded yet."""


@dataclass(frozen=True, slots=True)
class Answered[R]:
    """A human replied first. The value is the stored resolution."""

    value: R


@dataclass(frozen=True, slots=True)
class Cancelled[R]:
    """A turn stop or session close ended the wait with a resolution."""

    by: ResolvedBy
    value: R


@dataclass(frozen=True, slots=True)
class Expired:
    """No reply arrived before the request's deadline."""


@dataclass(frozen=True, slots=True)
class Consumed[R]:
    """The waiting worker took the result. The tombstone stays for conflicts."""

    previous: Answered[R] | Cancelled[R] | Expired


type RequestState[R] = Pending | Answered[R] | Cancelled[R] | Expired | Consumed[R]

_CANCEL_ACTORS = frozenset({ResolvedBy.TURN_STOPPED, ResolvedBy.SESSION_CLOSED})


class IllegalRequestTransition(Exception):
    """Raised for a move that the request lifecycle does not allow."""

    def __init__[R](self, state: RequestState[R] | None, event: RequestEvent) -> None:
        self.state = state
        self.event = event
        super().__init__(
            f"Request in phase {phase_of(state).value} cannot handle {event.value!r}"
        )


def phase_of[R](state: RequestState[R] | None) -> RequestPhase:
    """Return the coarse phase of a state, or PENDING for a missing one."""
    match state:
        case None | Pending():
            return RequestPhase.PENDING
        case Answered():
            return RequestPhase.ANSWERED
        case Cancelled():
            return RequestPhase.CANCELLED
        case Expired():
            return RequestPhase.EXPIRED
        case Consumed():
            return RequestPhase.CONSUMED
        case _ as unreachable:
            assert_never(unreachable)


def resolution_of[R](state: RequestState[R] | None) -> R | None:
    """Return the stored resolution, including one kept by a tombstone."""
    match state:
        case Answered(value=value) | Cancelled(value=value):
            return value
        case Consumed(previous=previous):
            return resolution_of(previous)
        case None | Pending() | Expired():
            return None
        case _ as unreachable:
            assert_never(unreachable)


def next_request_state[R](
    state: RequestState[R] | None,
    event: RequestEvent,
    *,
    value: R | None = None,
    by: ResolvedBy | None = None,
) -> RequestState[R]:
    """Apply one event. Every unlisted move raises IllegalRequestTransition."""
    match state:
        case None if event is RequestEvent.CREATE:
            return Pending()
        case Pending() if (
            event is RequestEvent.ANSWER and by is ResolvedBy.USER and value is not None
        ):
            return Answered(value)
        case Pending() if (
            event is RequestEvent.CANCEL
            and by is not None
            and by in _CANCEL_ACTORS
            and value is not None
        ):
            return Cancelled(by, value)
        case Pending() if event is RequestEvent.EXPIRE:
            return Expired()
        case Answered() | Cancelled() | Expired() if event is RequestEvent.CONSUME:
            return Consumed(state)
        case _:
            raise IllegalRequestTransition(state, event)
