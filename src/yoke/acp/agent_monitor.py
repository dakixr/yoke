"""Session-wide agent observation survives foreground turn settlement."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, assert_never

from yoke.acp.observation.agents import AgentRoster, Update
from yoke.acp.observation.errors import NativeHttpError
from yoke.acp.observation.hub import (
    HubEvent,
    NativeEventHub,
    ReconcileTick,
    StreamConnected,
    StreamDisconnected,
    StreamEvent,
    Tick,
)

if TYPE_CHECKING:
    from yoke.acp.native import NativeClient

LOGGER = logging.getLogger(__name__)


class AgentMonitor:
    """One reconnecting native stream for all attached ACP sessions."""

    def __init__(
        self,
        native: NativeClient,
        *,
        reconciliation_tick: Tick | None = None,
        reconnect_tick: Tick | None = None,
    ) -> None:
        self.native = native
        self._lock = asyncio.Lock()
        self._sessions: dict[str, AgentRoster] = {}
        self._closed = False
        self._unsupported = False
        self._capability_checked = False
        self._subscribed = False
        self._owns_hub = reconciliation_tick is not None or reconnect_tick is not None
        self._hub = (
            NativeEventHub(
                native,
                reconciliation_tick=reconciliation_tick,
                reconnect_tick=reconnect_tick,
            )
            if self._owns_hub
            else native.event_hub
        )

    @property
    def active(self) -> bool:
        return self._subscribed and self._hub.active

    async def attach(self, session_id: str, update: Update) -> None:
        """Replay an initial roster without requiring a prompt or process tool."""
        async with self._lock:
            if self._closed or self._unsupported:
                return
            if not self._capability_checked:
                await self._check_capability()
                if self._unsupported:
                    return
            self._sessions[session_id] = AgentRoster(session_id, update)
            try:
                await self._refresh(session_id)
            except Exception:  # noqa: BLE001 - agent observation is optional; session attach must not fail
                LOGGER.warning("Initial agent observation unavailable")
            if self._unsupported:
                self._sessions.clear()
            elif self._sessions and not self._subscribed:
                await self._hub.subscribe(self._on_event)
                self._subscribed = True

    async def _check_capability(self) -> None:
        try:
            async with asyncio.timeout(10):
                spec = await self.native.request("GET", "openapi.json")
            paths = spec.get("paths") if isinstance(spec, dict) else None
            route = paths.get("/api/v1/agent-run") if isinstance(paths, dict) else None
            self._unsupported = not isinstance(route, dict) or "get" not in route
            self._capability_checked = True
        except Exception:  # noqa: BLE001 - falls back to probing the endpoint when OpenAPI discovery fails
            # Try the endpoint directly if OpenAPI discovery is unavailable.
            pass

    async def _on_event(self, event: HubEvent) -> None:
        match event:
            case StreamDisconnected():
                async with self._lock:
                    await self._lost()
            case ReconcileTick() | StreamConnected():
                # Every connect re-reads: it closes the race between the
                # initial snapshot and the stream subscription.
                async with self._lock:
                    await self._refresh_sessions(None)
            case StreamEvent(type="session.agent.updated", session_id=session_id):
                async with self._lock:
                    await self._refresh_sessions(session_id)
            case StreamEvent():
                return
            case _:
                assert_never(event)

    async def _refresh_sessions(self, target: str | None) -> None:
        for session_id in list(self._sessions):
            if target is None or target == session_id:
                await self._refresh(session_id)
        if self._unsupported:
            await self._lost()
            self._sessions.clear()
            await self._unsubscribe()

    async def _refresh(self, session_id: str) -> None:
        try:
            async with asyncio.timeout(10):
                items = await self.native.data(
                    "GET", "agent-run", params={"sessionID": session_id}
                )
        except NativeHttpError as exc:
            if exc.status == 404 and self._capability_checked:
                roster = self._sessions.pop(session_id, None)
                if roster is not None:
                    await roster.lost()
                return
            if exc.status in (404, 405, 501):
                self._unsupported = True
                return
            raise
        await self._sessions[session_id].reconcile(items)
        # A successful read establishes support even if OpenAPI discovery failed.
        self._capability_checked = True

    async def _lost(self) -> None:
        for roster in self._sessions.values():
            await self._publish_lost(roster, "Could not publish lost agent observation")

    @staticmethod
    async def _publish_lost(roster: AgentRoster, warning: str) -> None:
        try:
            async with asyncio.timeout(5):
                await roster.lost()
        except Exception:  # noqa: BLE001 - lost-roster publish is best effort for each session
            LOGGER.warning(warning)

    async def _unsubscribe(self) -> None:
        if self._subscribed:
            self._subscribed = False
            await self._hub.unsubscribe(self._on_event)

    async def detach(self, session_id: str) -> None:
        """Release one session's observation without signalling any process."""
        async with self._lock:
            roster = self._sessions.pop(session_id, None)
            if roster is not None:
                await self._publish_lost(roster, "Could not close agent observation")
            empty = not self._sessions
        if empty:
            await self._unsubscribe()

    async def close(self) -> None:
        """Close every watcher, leaving native jobs untouched."""
        self._closed = True
        await self._unsubscribe()
        if self._owns_hub:
            await self._hub.close()
        async with self._lock:
            await self._lost()
            self._sessions.clear()
