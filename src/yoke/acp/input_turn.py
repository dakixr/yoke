"""One ACP prompt's native input ownership and settlement loop."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING

from yoke._json import is_json_dict, is_json_list, is_mapping
from yoke.acp.native import NativeStreamResync, fail
from yoke.acp.prompting import InlineAttachment
from yoke.acp.state import ActiveTurn

if TYPE_CHECKING:
    from yoke.acp.native import Emit, NativeClient

LOGGER = logging.getLogger(__name__)


def _history_items(page: Mapping[str, object]) -> list[Mapping[str, object]]:
    items = page.get("data")
    if not isinstance(items, list):
        return []
    return [item for item in items if is_mapping(item)]


def _history_seq(item: Mapping[str, object], fallback: int) -> int:
    durable = item.get("durable")
    if is_mapping(durable) and type(durable.get("seq")) is int:
        seq = durable["seq"]
        assert isinstance(seq, int)
        return seq
    return fallback


class InputTurn:
    """Own one input through authoritative daemon phases."""

    def __init__(
        self,
        native: NativeClient,
        *,
        attachments: list[InlineAttachment] | None = None,
        continuation: bool = False,
    ) -> None:
        self.native = native
        self._attachments = attachments
        self._continuation = continuation
        self._queue: asyncio.Queue[dict[str, object]] = asyncio.Queue(maxsize=1024)
        self._ready = asyncio.Event()
        self._stream: asyncio.Task[None] | None = None
        self._admitted = False
        self._finished = False
        self._after = 0
        self._outcome: str | None = None
        self._session_id = ""
        self._input_id = ""
        self._work: ActiveTurn | None = None
        self._emit: Emit | None = None

    async def run(
        self,
        session_id: str,
        text: str,
        input_id: str,
        work: ActiveTurn,
        emit: Emit,
    ) -> str:
        """Admit one prompt and bridge native lifecycle events until settlement."""
        self._session_id = session_id
        self._input_id = input_id
        self._work = work
        self._emit = emit
        work.input_id = input_id
        self._start_stream()
        try:
            await asyncio.wait_for(self._ready.wait(), 30)
            await self._check_stream()
            await self._ensure_unused_input_id()
            # A valid ACP prompt has already been accepted by the client. Even
            # when cancellation wins during setup, admit its input before stop
            # checkpoints it; otherwise rapid steering silently loses messages.
            await self._admit(text)
            await self._read_input()
            await self._drive_until_settled()
            return await self._finish()
        finally:
            await self._shielded_release()

    def _start_stream(self) -> None:
        self._queue = asyncio.Queue(maxsize=1024)
        self._ready = asyncio.Event()
        self._stream = asyncio.create_task(self.native.events(self._queue, self._ready))

    def _observe(self, data: Mapping[str, object]) -> None:
        assert self._work is not None
        raw_rev = data.get("inputRevision")
        revision = raw_rev if type(raw_rev) is int else None
        if self._work.phase in {"settled", "removed"} or (
            revision is not None and revision <= self._work.input_revision
        ):
            return
        if revision is not None:
            self._work.input_revision = revision
        previous = self._work.phase
        self._work.phase = str(data["phase"])
        LOGGER.debug(
            "machine=acp_input id=%s from=%s to=%s revision=%s",
            self._input_id,
            previous,
            self._work.phase,
            self._work.input_revision,
        )
        if self._work.phase == "settled":
            self._outcome = str(data["outcome"])
        elif self._work.phase == "removed":
            self._outcome = "stopped"
        elif self._work.phase == "paused":
            cause = data.get("pauseCause") or "user"
            raise fail(f"Native input {self._input_id} remains paused ({cause})")

    async def _read_input(self) -> None:
        snapshot = await self.native.record(
            "GET",
            self.native.path(self._session_id, "/input"),
            params={"live": False},
        )
        inputs = snapshot["inputs"]
        if not is_json_list(inputs):
            raise fail("Native input snapshot is invalid")
        record: Mapping[str, object] | None = None
        for item in inputs:
            if not is_mapping(item):
                raise fail("Native input snapshot is invalid")
            if item["id"] == self._input_id:
                record = item
                break
        if record is None:
            raise fail("Native admitted input is missing from its snapshot")
        self._observe({**record, "inputRevision": snapshot["inputRevision"]})

    async def _handle_event(self, item: Mapping[str, object]) -> None:
        assert self._emit is not None
        if item.get("sessionID") != self._session_id:
            return
        kind = str(item["type"])
        raw_data = item.get("data")
        if not is_json_dict(raw_data):
            return
        if "permission" in kind or "question" in kind:
            return  # SessionNotifications owns bidirectional client requests.
        if raw_data.get("inputID") != self._input_id:
            return
        if kind == "session.input.changed":
            self._observe(raw_data)
        await self._emit(kind, raw_data)

    async def _check_stream(self) -> None:
        recovered = False
        while self._stream is not None and self._stream.done():
            try:
                await self._stream
            except NativeStreamResync:
                # Reopen before history/input reads. Another overflow during
                # catch-up repeats recovery without readmitting the prompt.
                self._start_stream()
                await asyncio.wait_for(self._ready.wait(), 30)
                recovered = True
            else:
                raise fail("Native event stream disconnected")
        if recovered and self._admitted:
            await self._read_input()

    async def _drain_queue(self) -> None:
        await self._check_stream()
        while not self._queue.empty():
            await self._handle_event(self._queue.get_nowait())

    async def _ensure_unused_input_id(self) -> None:
        while True:
            page = await self.native.request(
                "GET",
                self.native.path(self._session_id, "/history"),
                params={"after": self._after, "limit": 200},
            )
            for item in _history_items(page):
                self._after = _history_seq(item, self._after)
                data = item.get("data")
                if is_mapping(data) and data.get("inputID") == self._input_id:
                    raise fail(
                        "Input ID already exists; resume native history instead of retrying the prompt"
                    )
            if not page["hasMore"]:
                return

    async def _admit(self, text: str) -> None:
        prompt: dict[str, object] = {"text": text}
        if self._continuation:
            prompt["continuation"] = True
        if self._attachments:
            prompt["attachments"] = [
                await self._upload(attachment) for attachment in self._attachments
            ]
        self._admitted = True
        receipt = await self.native.record(
            "POST",
            self.native.path(self._session_id, "/prompt"),
            json={"id": self._input_id, "prompt": prompt, "delivery": "queue"},
        )
        if receipt.get("id") != self._input_id or receipt["phase"] == "removed":
            raise fail("Native admission receipt is invalid or removed")
        admitted_seq = receipt.get("admittedSeq", self._after)
        if not isinstance(admitted_seq, int):
            raise fail("Native admission receipt is invalid or removed")
        self._after = max(self._after, admitted_seq)

    async def _upload(self, attachment: InlineAttachment) -> dict[str, object]:
        uploaded = await self.native.record(
            "POST",
            "upload",
            params={"sessionID": self._session_id},
            files={"file": (attachment.name, attachment.data, attachment.mime)},
        )
        return {
            "type": "file",
            "uri": uploaded["uri"],
            "name": uploaded["name"],
            "mime": uploaded["mime"],
        }

    async def _poll_history(self) -> bool:
        page = await self.native.request(
            "GET",
            self.native.path(self._session_id, "/history"),
            params={"after": self._after, "limit": 200},
        )
        for item in _history_items(page):
            self._after = _history_seq(item, self._after)
            data = item.get("data")
            if not is_mapping(data) or data.get("inputID") != self._input_id:
                continue
            if item.get("type") == "session.input.changed":
                self._observe(data)
        return bool(page["hasMore"])

    async def _drive_until_settled(self) -> None:
        assert self._work is not None
        while self._outcome is None:
            await self._drain_queue()
            if self._outcome is not None:
                return
            if self._work.cancel:
                self._observe(
                    await self.native.cancel_input(self._session_id, self._input_id)
                )
                self._work.wake.clear()
                self._work.cancel = False
                if self._outcome is not None:
                    return
            has_more = await self._poll_history()
            if self._outcome is not None or has_more:
                continue
            await self._wait_once()

    async def _wait_once(self) -> None:
        assert self._work is not None and self._stream is not None
        incoming = asyncio.create_task(self._queue.get())
        stopped = asyncio.create_task(self._work.wake.wait())
        waited = asyncio.create_task(
            self.native.data(
                "POST", self.native.path(self._session_id, "/wait?timeoutMs=1000")
            )
        )
        try:
            done, _ = await asyncio.wait(
                [incoming, stopped, waited, self._stream],
                return_when=asyncio.FIRST_COMPLETED,
            )
            if self._stream in done:
                await self._check_stream()
            if incoming in done:
                await self._handle_event(incoming.result())
            if waited in done:
                waited.result()
                await self._read_input()
        finally:
            for task in (incoming, stopped, waited):
                task.cancel()
            await asyncio.gather(incoming, stopped, waited, return_exceptions=True)

    async def _finish(self) -> str:
        assert self._work is not None and self._emit is not None
        if self._outcome == "stopped" and self._work.phase != "removed":
            await self.native.drained(self._session_id)
        self._finished = True
        await self._drain_queue()
        if self._outcome == "stopped":
            return "cancelled"
        if self._outcome != "completed":
            raise fail("Native runtime failed")
        await self.native.final_answer(
            self._session_id,
            self._input_id,
            self._emit,
            continuation=self._continuation,
        )
        return "end_turn"

    async def _shielded_release(self) -> None:
        async def release() -> None:
            if self._stream is not None:
                self._stream.cancel()
                await asyncio.gather(self._stream, return_exceptions=True)
            if self._admitted and not self._finished:
                await self.native.cancel_input(self._session_id, self._input_id)

        cleanup = asyncio.create_task(release())
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
        cleanup.result()
        if cancelled:
            raise asyncio.CancelledError
