"""Shared ephemeral subprocess runtime and cooperative cancellation helpers."""

from __future__ import annotations

import asyncio
import codecs
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager

from anyio import CancelScope, CapacityLimiter
from anyio.to_thread import run_sync

from yoke.agent.tools.base import LocalTool
from yoke.agent.tools.command_process import CommandProcessManager
from yoke.agent.tools.command_process.process import ManagedCommandProcess
from yoke.mcp_server.execution import processes
from yoke.mcp_server.execution.processes import ProcessRead


class UTF8CommandProcess(ManagedCommandProcess):
    """Managed command process with incremental UTF-8 character decoding."""

    decoder_factory = staticmethod(
        lambda: codecs.getincrementaldecoder("utf-8")(errors="replace")
    )


class MCPProcessManager(CommandProcessManager):
    """Use the normal process lifecycle with a reader that retains whole characters."""

    _managed_process_factory = UTF8CommandProcess


async def settle[T](
    operation: Callable[[], Awaitable[T]], cancel: threading.Event
) -> T:
    """Signal cancellation, then join work and its cleanup before propagating it."""

    async def invoke() -> T:
        return await operation()

    worker = asyncio.create_task(invoke())
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        cancel.set()
        with CancelScope(shield=True):
            while not worker.done():
                try:
                    await asyncio.wait([worker])
                except asyncio.CancelledError:
                    continue
        if not worker.cancelled():
            worker.exception()
        raise


@asynccontextmanager
async def admission(
    semaphore: asyncio.Semaphore, cancelled: Callable[[], bool]
) -> AsyncGenerator[bool]:
    """Do not occupy a slot or start queued work after cooperative cancellation."""
    acquired = False
    try:
        while not cancelled():
            try:
                await asyncio.wait_for(semaphore.acquire(), timeout=0.05)
                acquired = True
                break
            except TimeoutError:
                continue
        yield acquired and not cancelled()
    finally:
        if acquired:
            semaphore.release()


def cancelled_result() -> dict[str, object]:
    """Standard cancelled outcome for cooperative process admission."""
    return {"ok": False, "reason": "cancelled", "cancelled": True}


class ProcessRuntime:
    """Coordinate tool calls around one service-global process manager."""

    def __init__(
        self,
        *,
        command_environment: Mapping[str, str],
        max_concurrent_calls: int,
        max_concurrent_process_starts: int,
    ) -> None:
        self.manager = MCPProcessManager(base_environment=command_environment)
        self._total = asyncio.Semaphore(max_concurrent_calls)
        self._process_starts = asyncio.Semaphore(max_concurrent_process_starts)
        self._controls = asyncio.Semaphore(max_concurrent_calls)
        self._control_threads = CapacityLimiter(max_concurrent_calls)
        self._reads = asyncio.Semaphore(max_concurrent_calls)
        self._read_threads = CapacityLimiter(max_concurrent_calls)
        self._patch_lock = asyncio.Lock()

    async def run_operation[T](self, operation: Callable[[], T]) -> T:
        """Run blocking service work under the shared call capacity limit."""
        async with self._total:
            return await run_sync(operation)

    async def read_process(
        self, request: ProcessRead, *, cancel: threading.Event | None = None
    ) -> dict[str, object]:
        """Observe process history using capacity reserved for readers."""
        return await processes.read(
            self.manager,
            request,
            cancel=cancel,
            slots=self._reads,
            limiter=self._read_threads,
        )

    @asynccontextmanager
    async def patch_guard(self) -> AsyncGenerator[None]:
        """Serialize patch recipes with individual apply_patch calls."""
        async with self._patch_lock:
            yield

    async def execute(
        self, name: str, tool: LocalTool, *, cancel: threading.Event
    ) -> dict[str, object]:
        """Run one parsed tool with narrow runtime coordination."""
        if name in {"command_exec", "python_exec", "process_input"}:
            return await settle(lambda: self._process(name, tool, cancel), cancel)
        if name == "process_cancel":
            async with self._controls:
                return await run_sync(tool.execute, limiter=self._control_threads)
        async with self._total:
            if name == "apply_patch":
                async with self._patch_lock:
                    return await run_sync(tool.execute)
            return await run_sync(tool.execute)

    async def _process(
        self, name: str, tool: LocalTool, cancel: threading.Event
    ) -> dict[str, object]:
        slots = self._controls if name == "process_input" else self._process_starts
        async with admission(slots, cancel.is_set) as admitted:
            if not admitted:
                return cancelled_result()
            if name == "process_input":
                return await run_sync(tool.execute, limiter=self._control_threads)
            async with admission(self._total, cancel.is_set) as admitted_total:
                if not admitted_total:
                    return cancelled_result()
                return await asyncio.to_thread(tool.execute)

    async def close(self) -> None:
        """Terminate live children and discard all ephemeral coordination state."""
        await run_sync(self.manager.close)
