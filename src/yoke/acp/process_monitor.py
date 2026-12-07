"""Read-only ACP observation of runtime-owned background processes."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, assert_never
from urllib.parse import quote

from yoke._json import is_json_dict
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
type Update = Callable[[str, dict[str, object]], Awaitable[None]]
_STATUS_REASON = {
    "running": "Process is running.",
    "completed": "Process completed.",
    "failed": "Process failed.",
    "stopped": "Process stopped.",
    "unknown": "Monitoring disconnected; process status is unknown.",
}


def _state(info: Mapping[str, object]) -> str:
    status = info.get("status")
    code = info.get("exitCode")
    if status == "running":
        return "running"
    if type(code) is int and code < 0:
        return "stopped"
    if status == "failed" or (type(code) is int and code != 0):
        return "failed"
    if status == "exited" and type(code) is int and code == 0:
        return "completed"
    return "unknown"


def _short(text: str, size: int) -> str:
    return text if len(text) <= size else text[: size - 3] + "..."


def _tail_summary(info: Mapping[str, object] | None) -> str:
    output = info.get("output") if info else None
    tail = output.get("tail", "") if isinstance(output, Mapping) else ""
    summary = tail if isinstance(tail, str) else ""
    if len(summary) > 4000:
        marker = "[Earlier output truncated]\n"
        return marker + summary[-(4000 - len(marker)) :]
    return summary


class _Observed:
    def __init__(
        self,
        session_id: str,
        runtime_id: int,
        info: Mapping[str, object],
        tool_call_id: str,
        update: Update,
    ) -> None:
        self.session_id = session_id
        self.runtime_id = runtime_id
        self.process_id = str(info["processID"])
        self.command = str(info["command"])
        self.tool_call_id = tool_call_id
        self.update = update
        self.sent: tuple[str, str, int | None] | None = None

    async def publish(self, info: Mapping[str, object] | None) -> str:
        state = _state(info) if info is not None else "unknown"
        summary = _tail_summary(info)
        raw_code = info.get("exitCode") if info else None
        code = raw_code if type(raw_code) is int else None
        signature = (state, summary, code)
        if self.sent == signature:
            return state
        reason = (
            "Process exit status is unknown."
            if state == "unknown" and info is not None
            else _STATUS_REASON[state]
        )
        text = reason + ("\n" + summary if summary else "")
        raw_elapsed = info.get("elapsedMs") if info else None
        raw: dict[str, object] = {
            "type": "yoke_process",
            "processId": self.process_id,
            "status": state,
            "command": _short(self.command, 200),
            "exitCode": code,
            "elapsedMs": max(0, raw_elapsed) if type(raw_elapsed) is int else 0,
            "toolUseId": self.tool_call_id,
        }
        if summary:
            raw["summary"] = summary
        acp_status = (
            "in_progress"
            if state == "running"
            else "completed"
            if state == "completed"
            else "failed"
        )
        await self.update(
            self.session_id,
            {
                "sessionUpdate": "tool_call"
                if self.sent is None
                else "tool_call_update",
                "toolCallId": f"yoke-process:{self.process_id}",
                "kind": "other",
                "title": _short("Monitoring " + " ".join(self.command.split()), 200),
                "status": acp_status,
                "rawOutput": raw,
                "content": [
                    {
                        "type": "content",
                        "content": {"type": "text", "text": _short(text, 4000)},
                    }
                ],
            },
        )
        self.sent = signature
        return state


class ProcessMonitor:
    """Observe runtime-owned background processes through the shared event hub."""

    def __init__(
        self,
        native: NativeClient,
        *,
        reconciliation_tick: Tick | None = None,
    ) -> None:
        self.native = native
        self._lock = asyncio.Lock()
        self._observed: dict[str, _Observed] = {}
        self._closed = False
        self._subscribed = False
        self._owns_hub = reconciliation_tick is not None
        self._hub = (
            NativeEventHub(native, reconciliation_tick=reconciliation_tick)
            if self._owns_hub
            else native.event_hub
        )

    @property
    def active(self) -> bool:
        return self._subscribed and self._hub.active

    async def track(
        self, session_id: str, runtime_id: int, tool_call_id: str, update: Update
    ) -> None:
        """Publish an initial snapshot before returning; never fail the real tool."""
        if type(runtime_id) is not int or runtime_id < 0 or not session_id:
            return
        try:
            async with self._lock:
                if self._closed:
                    return
                await self._ensure_subscribed()
                if self._closed:
                    return
                await self._register(session_id, runtime_id, tool_call_id, update)
        except Exception:
            LOGGER.exception("Failed to start process observation")
            async with self._lock:
                empty = not self._observed
            if empty:
                await self._unsubscribe()

    async def _ensure_subscribed(self) -> None:
        if not self._subscribed:
            await self._hub.subscribe(self._on_event)
            self._subscribed = True
            await self._hub.ready.wait()

    async def _register(
        self, session_id: str, runtime_id: int, tool_call_id: str, update: Update
    ) -> None:
        info = await self._find_process(session_id, runtime_id)
        if info is None:
            return
        process_id = info.get("processID")
        if not isinstance(process_id, str) or not process_id:
            raise ValueError("Invalid process ID")
        if process_id in self._observed:
            return
        observed = _Observed(session_id, runtime_id, info, tool_call_id, update)
        try:
            snapshot = await self._snapshot(session_id, runtime_id, process_id)
        except Exception:
            LOGGER.exception("Initial process snapshot failed")
            await observed.publish(None)
            return
        self._observed[process_id] = observed
        try:
            state = await observed.publish(snapshot)
        except Exception:
            self._observed.pop(process_id, None)
            raise
        if state != "running":
            self._observed.pop(process_id, None)

    async def _find_process(
        self, session_id: str, runtime_id: int
    ) -> dict[str, object] | None:
        items = await self.native.data(
            "GET", "process", params={"sessionID": session_id, "limit": 200}
        )
        if not isinstance(items, list):
            raise ValueError("Invalid process list")
        return next(
            (
                item
                for item in items
                if is_json_dict(item)
                and item.get("sessionID") == session_id
                and item.get("runtimeSessionID") == runtime_id
            ),
            None,
        )

    async def _on_event(self, event: HubEvent) -> None:
        match event:
            case StreamDisconnected():
                async with self._lock:
                    await self._clear_all()
            case ReconcileTick() | StreamConnected(reconnected=True):
                async with self._lock:
                    await self._refresh_matching(None)
            case StreamConnected():
                return
            case StreamEvent(type="session.process.updated", session_id=session_id):
                async with self._lock:
                    await self._refresh_matching(session_id)
            case StreamEvent():
                return
            case _:
                assert_never(event)

    async def _refresh_matching(self, target_session: str | None) -> None:
        for process_id, observed in list(self._observed.items()):
            if target_session is not None and observed.session_id != target_session:
                continue
            await self._refresh_one(process_id, observed)

    async def _refresh_one(self, process_id: str, observed: _Observed) -> None:
        try:
            info = await self._snapshot(
                observed.session_id, observed.runtime_id, process_id
            )
            if await observed.publish(info) != "running":
                self._observed.pop(process_id, None)
        except Exception:
            LOGGER.exception("Process observation refresh failed")
            try:
                await observed.publish(None)
            finally:
                self._observed.pop(process_id, None)

    async def _snapshot(
        self, session_id: str, runtime_id: int, process_id: str
    ) -> dict[str, object]:
        info = await self.native.data("GET", "process/" + quote(process_id, safe=""))
        if (
            not is_json_dict(info)
            or info.get("processID") != process_id
            or info.get("sessionID") != session_id
            or info.get("runtimeSessionID") != runtime_id
        ):
            raise ValueError("Process ownership changed")
        return info

    async def _clear_all(self) -> None:
        pending = list(self._observed.values())
        self._observed.clear()
        for observed in pending:
            try:
                await observed.publish(None)
            except Exception:
                LOGGER.exception("Failed to clear process observation")

    async def _unsubscribe(self) -> None:
        if self._subscribed:
            self._subscribed = False
            await self._hub.unsubscribe(self._on_event)

    async def close(self) -> None:
        """End observation, not the underlying jobs."""
        self._closed = True
        async with self._lock:
            await self._clear_all()
        await self._unsubscribe()
        if self._owns_hub:
            await self._hub.close()
