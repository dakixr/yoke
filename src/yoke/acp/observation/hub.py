"""One reconnecting native SSE subscription shared by ACP observers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from yoke._json import is_mapping

if TYPE_CHECKING:
    from yoke.acp.native import NativeClient

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class StreamEvent:
    type: str
    session_id: str | None
    data: dict[str, object]


@dataclass(frozen=True, slots=True)
class ReconcileTick:
    pass


@dataclass(frozen=True, slots=True)
class StreamConnected:
    """The stream is subscribed; ``reconnected`` is false for the first connect."""

    reconnected: bool


@dataclass(frozen=True, slots=True)
class StreamDisconnected:
    pass


type HubEvent = StreamEvent | ReconcileTick | StreamConnected | StreamDisconnected
type EventCallback = Callable[[HubEvent], Awaitable[None]]
type Tick = Callable[[], Awaitable[None]]


def _parse_event(raw: Mapping[str, object]) -> StreamEvent | None:
    event_type = raw.get("type")
    if not isinstance(event_type, str):
        return None
    raw_sid = raw.get("sessionID")
    raw_data = raw.get("data")
    return StreamEvent(
        type=event_type,
        session_id=raw_sid if isinstance(raw_sid, str) else None,
        data=dict(raw_data) if is_mapping(raw_data) else {},
    )


class NativeEventHub:
    """Fan out one native event stream and reconciliation tick to subscribers."""

    def __init__(
        self,
        native: NativeClient,
        *,
        reconciliation_tick: Tick | None = None,
        reconnect_tick: Tick | None = None,
    ) -> None:
        self.native = native
        self._tick = reconciliation_tick or (lambda: asyncio.sleep(15))
        self._retry = reconnect_tick or (lambda: asyncio.sleep(1))
        self._callbacks: set[EventCallback] = set()
        self._task: asyncio.Task[None] | None = None
        self._closed = False
        self.ready = asyncio.Event()

    @property
    def active(self) -> bool:
        return self._task is not None and not self._task.done()

    async def subscribe(self, callback: EventCallback) -> None:
        if self._closed:
            return
        self._callbacks.add(callback)
        if not self.active:
            self.ready = asyncio.Event()
            self._task = asyncio.create_task(self._watch())

    async def unsubscribe(self, callback: EventCallback) -> None:
        self._callbacks.discard(callback)
        if not self._callbacks and self._task is not None:
            if self._task is asyncio.current_task():
                return
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _watch(self) -> None:
        reconnected = False
        try:
            while self._callbacks and not self._closed:
                try:
                    await self._pump(reconnected=reconnected)
                except Exception:  # noqa: BLE001 - any stream failure triggers a reconnect instead of ending observation
                    LOGGER.warning(
                        "Native observation stream disconnected; reconnecting"
                    )
                    reconnected = True
                    await self._publish(StreamDisconnected())
                    if self._callbacks and not self._closed:
                        await self._retry()
        finally:
            if self._task is asyncio.current_task():
                self._task = None

    async def _pump(self, *, reconnected: bool) -> None:
        queue: asyncio.Queue[dict[str, object]] = asyncio.Queue(maxsize=1024)
        self.ready.clear()
        stream = asyncio.create_task(self.native.events(queue, self.ready))
        tick = asyncio.ensure_future(self._tick())
        try:
            await asyncio.wait_for(self.ready.wait(), 10)
            if stream.done():
                await stream
                raise RuntimeError("Native event stream ended")
            await self._publish(StreamConnected(reconnected))
            while self._callbacks and not self._closed:
                tick = await self._step(queue, stream, tick)
        finally:
            stream.cancel()
            tick.cancel()
            await asyncio.gather(stream, tick, return_exceptions=True)

    async def _step(
        self,
        queue: asyncio.Queue[dict[str, object]],
        stream: asyncio.Task[None],
        tick: asyncio.Future[None],
    ) -> asyncio.Future[None]:
        incoming = asyncio.create_task(queue.get())
        try:
            done, _ = await asyncio.wait(
                (incoming, stream, tick), return_when=asyncio.FIRST_COMPLETED
            )
            if stream in done:
                await stream
                raise RuntimeError("Native event stream ended")
            if tick in done:
                await tick
                await self._publish(ReconcileTick())
                tick = asyncio.ensure_future(self._tick())
            if incoming in done and (parsed := _parse_event(incoming.result())):
                await self._publish(parsed)
            return tick
        finally:
            incoming.cancel()
            await asyncio.gather(incoming, return_exceptions=True)

    async def _publish(self, event: HubEvent) -> None:
        for callback in tuple(self._callbacks):
            try:
                await callback(event)
            except Exception:
                LOGGER.exception("ACP observation subscriber failed")

    async def close(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._task = None
        self._callbacks.clear()
