"""Physical worker completion independent of asyncio controller cancellation."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import suppress
from typing import TYPE_CHECKING

from yoke.http.runtime.reaper import retire_resource

if TYPE_CHECKING:
    from yoke.agent.loop.agent import RuntimeAgent
    from yoke.http.runtime.turns import TurnOutcome

type RetireAgent = Callable[[RuntimeAgent | None], object]

LOGGER = logging.getLogger(__name__)


def retain_cancelled_worker(
    worker: Future[TurnOutcome],
    *,
    loop: asyncio.AbstractEventLoop,
    retire_agent: RetireAgent,
    release_slot: Callable[[], None],
    release_resources: Callable[[], None] | None = None,
    completed: Callable[[], None] | None = None,
) -> None:
    """Reap a worker outcome and release its slot at physical completion.

    Logical user interruption keeps its immediate lane release. The controller
    can join this completion during normal finalization or leave it owned by
    callbacks when canceled.
    """

    def release_owned() -> None:
        try:
            if release_resources is not None:
                release_resources()
        finally:
            if completed is not None:
                completed()

    def worker_completed(done: Future[TurnOutcome]) -> None:
        cleanup: object = None
        try:
            try:
                outcome = done.result()
            except BaseException:  # executor cancellation has no owned outcome
                LOGGER.exception("HTTP controller worker did not return.")
                agent = None
            else:
                agent = outcome.agent
            try:
                cleanup = retire_agent(agent)
            except BaseException:
                LOGGER.exception("HTTP worker retirement failed.")
                cleanup = _retry_retirement(retire_agent, agent)
        finally:
            try:
                if isinstance(cleanup, Future):
                    cleanup.add_done_callback(lambda _done: release_owned())
                else:
                    release_owned()
            finally:
                # A closed loop has no admission lane to release.
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(release_slot)

    worker.add_done_callback(worker_completed)


def _retry_retirement(
    retire_agent: RetireAgent, agent: RuntimeAgent | None
) -> Future[None]:
    """Do not acknowledge completion when cleanup ownership transfer failed."""
    transferred = False
    cleanup: object = None

    def attempt() -> bool:
        nonlocal transferred, cleanup
        if not transferred:
            cleanup = retire_agent(agent)
            transferred = True
        return not isinstance(cleanup, Future) or cleanup.done()

    return retire_resource(attempt)
