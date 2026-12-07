"""MCP-only orchestration over the shared process runtime and downstream clients."""

from __future__ import annotations

import asyncio
import secrets
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import cast

from anyio.to_thread import run_sync
from pydantic import BaseModel

from yoke.agent.tools.processes import ProcessCancelTool
from yoke.agent.tools.python_exec import PythonExecTool
from yoke.agent.tools.read import ReadTool
from yoke.mcp.manager import McpManager
from yoke.mcp_server.config import MCPServerConfig
from yoke.mcp_server.execution import gateway, wrappers
from yoke.mcp_server.execution.bridge import ComposePython, PythonBridge
from yoke.mcp_server.execution.models import (
    BatchItem,
    BatchRead,
    DownstreamCall,
    Inspect,
    ResultRead,
)
from yoke.mcp_server.execution.processes import ProcessCancel, ProcessRead
from yoke.mcp_server.process_runtime import (
    ProcessRuntime,
    admission,
    cancelled_result,
    settle,
)
from yoke.mcp_server.recipes.patch import CheckPatch, check_patch
from yoke.mcp_server.recipes.workspace import (
    SearchThenRead,
    WorkspaceSnapshot,
    search_then_read,
    snapshot,
)
from yoke.mcp_server.registry import (
    ACTION_TOOLS,
    LOCAL_TOOLS,
    apply_tool_arguments,
)
from yoke.mcp_server.results.store import ResultStore, project_batch
from yoke.mcp_server.tools import (
    MCPFdTool,
    MCPRipgrepTool,
    execute_search,
    read_local_file,
)
from yoke.mcp_server.transfers.files import (
    ExportFile,
    FileTransfers,
    ImportFiles,
    WriteBinary,
)

type _Handler = Callable[
    [BaseModel, threading.Event | None], Awaitable[dict[str, object]]
]


class ExecutionService:
    def __init__(
        self, config: MCPServerConfig, runtime: ProcessRuntime, manager: McpManager
    ) -> None:
        self.config = config
        self.runtime = runtime
        self.manager = manager
        self.store = ResultStore()
        self._patch_jobs = tempfile.TemporaryDirectory(prefix="yoke-patch-jobs-")
        self.transfers = FileTransfers(config.root)
        self.wrappers = wrappers.load(config.wrappers_file)
        read_tools = tuple(
            f"{wrapper.server}/{wrapper.tool}:{wrapper.digest}"
            for wrapper in self.wrappers.values()
            if wrapper.read_only
        )
        self.bridge = PythonBridge(self.dispatch, self.store, read_tools)
        self._orchestrations = asyncio.Semaphore(4)
        self._watchers: set[asyncio.Task[object]] = set()
        self._sessions: dict[int, str] = {}
        self._handlers: dict[type[BaseModel], _Handler] = {
            BatchRead: self._run_batch,
            Inspect: self._run_inspect,
            DownstreamCall: self._run_downstream,
            ComposePython: self._run_python,
            ResultRead: self._run_result_read,
            ProcessRead: self._run_process_read,
            ProcessCancel: self._run_process_cancel,
            SearchThenRead: self._run_search_then_read,
            WorkspaceSnapshot: self._run_workspace_snapshot,
            CheckPatch: self._run_check_patch,
            ImportFiles: self._run_import_files,
            WriteBinary: self._run_write_binary,
            ExportFile: self._run_export_file,
        }

    def validate_arguments(self, name: str, arguments: dict[str, object]) -> BaseModel:
        """Validate action arguments before dispatch can perform any work."""
        values = apply_tool_arguments(self.config, name, arguments)
        return ACTION_TOOLS[name].model.model_validate(values)

    async def dispatch(
        self,
        name: str,
        arguments: dict[str, object],
        *,
        cancel: threading.Event | None = None,
        validated: BaseModel | None = None,
    ) -> dict[str, object]:
        if cancel and cancel.is_set() and name != "process_read":
            return {"ok": False, "status": "cancelled", "reason": "cancelled"}
        if name in self.wrappers:
            return await self._dispatch_wrapper(name, arguments, cancel=cancel)
        if name not in ACTION_TOOLS:
            return await self._dispatch_local_fallback(name, arguments, cancel=cancel)
        request = (
            validated
            if validated is not None
            else self.validate_arguments(name, arguments)
        )
        handler = self._handlers.get(type(request))
        if handler is None:
            raise ValueError(f"Unsupported action: {name}")
        return await handler(request, cancel)

    async def _dispatch_wrapper(
        self,
        name: str,
        arguments: dict[str, object],
        *,
        cancel: threading.Event | None,
    ) -> dict[str, object]:
        wrapper = self.wrappers[name]
        return await self.dispatch(
            "mcp_call",
            {
                "server": wrapper.server,
                "tool": wrapper.tool,
                "schema_hash": wrapper.digest,
                "arguments": arguments,
            },
            cancel=cancel,
        )

    async def _dispatch_local_fallback(
        self,
        name: str,
        arguments: dict[str, object],
        *,
        cancel: threading.Event | None,
    ) -> dict[str, object]:
        try:
            return await self.local(name, arguments, cancel=cancel)
        except (ValueError, OSError) as exc:
            return {"ok": False, "status": "error", "error": str(exc)}

    async def local(
        self,
        name: str,
        arguments: dict[str, object],
        *,
        cancel: threading.Event | None = None,
    ) -> dict[str, object]:
        spec = LOCAL_TOOLS.get(name)
        if spec is None:
            raise ValueError("Unknown local tool")
        event = cancel or threading.Event()
        if name == "read_file":
            request = ReadTool.model_validate(arguments)
            return await self.runtime.run_operation(
                partial(
                    read_local_file,
                    self.config.root,
                    path=request.path,
                    offset=request.offset,
                    limit=request.limit,
                )
            )
        parsed = spec.tool_class.bind(
            root=self.config.root,
            command_process_manager=self.runtime.manager,
            skill_dirs=self.config.skill_dirs,
            mcp_manager=self.manager,
            cancel_requested=event.is_set,
            default_exec_wait_ms=min(
                self.config.default_yield_ms, self.config.max_remote_wait_ms
            ),
        ).parse_arguments(apply_tool_arguments(self.config, name, arguments))
        if isinstance(parsed, (MCPFdTool, MCPRipgrepTool)):
            return await self.runtime.run_operation(
                partial(execute_search, parsed, event)
            )
        return await self.runtime.execute(name, parsed, cancel=event)

    async def _run_batch(
        self, request: BaseModel, cancel: threading.Event | None
    ) -> dict[str, object]:
        del cancel
        return await self.batch(cast(BatchRead, request))

    async def _run_inspect(
        self, request: BaseModel, cancel: threading.Event | None
    ) -> dict[str, object]:
        del cancel
        return await run_sync(
            partial(gateway.inspect, self.manager, cast(Inspect, request))
        )

    async def _run_downstream(
        self, request: BaseModel, cancel: threading.Event | None
    ) -> dict[str, object]:
        call = cast(DownstreamCall, request)
        result = await self.runtime.run_operation(
            partial(
                gateway.call,
                self.manager,
                server=call.server,
                tool=call.tool,
                arguments=call.arguments,
                expected_hash=call.schema_hash,
                cancel_requested=cancel.is_set if cancel else None,
            )
        )
        if call.fields:
            return {
                "ok": result.get("ok", True),
                **{key: result[key] for key in call.fields if key in result},
            }
        return result

    async def _run_python(
        self, request: BaseModel, cancel: threading.Event | None
    ) -> dict[str, object]:
        return await self.python(cast(ComposePython, request), cancel=cancel)

    async def _run_result_read(
        self, request: BaseModel, cancel: threading.Event | None
    ) -> dict[str, object]:
        del cancel
        read = cast(ResultRead, request)
        return self.store.read(
            read.result_ref, cursor=read.cursor, limit=read.limit, fields=read.fields
        )

    async def _run_process_read(
        self, request: BaseModel, cancel: threading.Event | None
    ) -> dict[str, object]:
        return await self.runtime.read_process(
            cast(ProcessRead, request), cancel=cancel
        )

    async def _run_process_cancel(
        self, request: BaseModel, cancel: threading.Event | None
    ) -> dict[str, object]:
        req = cast(ProcessCancel, request)
        token = self._sessions.pop(req.session_id, None)
        if token is not None:
            self.bridge.revoke(token)
        tool = ProcessCancelTool.bind(
            root=self.config.root,
            command_process_manager=self.runtime.manager,
        ).parse_arguments(req.model_dump())
        return await self.runtime.execute(
            "process_cancel", tool, cancel=cancel or threading.Event()
        )

    async def _run_search_then_read(
        self, request: BaseModel, cancel: threading.Event | None
    ) -> dict[str, object]:
        del cancel
        return await search_then_read(cast(SearchThenRead, request), self.dispatch)

    async def _run_workspace_snapshot(
        self, request: BaseModel, cancel: threading.Event | None
    ) -> dict[str, object]:
        del cancel
        return await snapshot(
            self.config.root, cast(WorkspaceSnapshot, request), self.dispatch
        )

    async def _run_check_patch(
        self, request: BaseModel, cancel: threading.Event | None
    ) -> dict[str, object]:
        del cancel
        return await check_patch(
            self.config.root,
            cast(CheckPatch, request),
            self.dispatch,
            self.runtime.patch_guard(),
            Path(self._patch_jobs.name),
        )

    async def _run_import_files(
        self, request: BaseModel, cancel: threading.Event | None
    ) -> dict[str, object]:
        del cancel
        return await self.runtime.run_operation(
            partial(self.transfers.imports, cast(ImportFiles, request))
        )

    async def _run_write_binary(
        self, request: BaseModel, cancel: threading.Event | None
    ) -> dict[str, object]:
        del cancel
        return await self.runtime.run_operation(
            partial(self.transfers.write, cast(WriteBinary, request))
        )

    async def _run_export_file(
        self, request: BaseModel, cancel: threading.Event | None
    ) -> dict[str, object]:
        del cancel
        return await self.runtime.run_operation(
            partial(self.transfers.export, cast(ExportFile, request))
        )

    async def batch(self, request: BatchRead) -> dict[str, object]:
        started = time.monotonic()
        deadline = started + request.deadline_ms / 1000
        semaphore = asyncio.Semaphore(request.max_concurrency)
        run_id = secrets.token_urlsafe(16)
        budget = min(64000, request.max_output_tokens * 4)
        tasks = [
            asyncio.create_task(self._batch_item(item, semaphore, deadline))
            for item in request.items
        ]
        settled = await _await_batch_tasks(tasks, timeout=request.deadline_ms / 1000)
        results: list[dict[str, object]] = [
            result
            if isinstance(result, dict)
            else {
                "id": item.id,
                "status": "cancelled",
                "error": "Batch deadline expired",
            }
            for item, result in zip(request.items, settled, strict=True)
        ]
        return project_batch(
            {
                "ok": True,
                "run_id": run_id,
                "items": results,
                "operations": sum(r["status"] != "skipped" for r in results),
                "elapsed_ms": round((time.monotonic() - started) * 1000),
            },
            self.store,
            budget,
        )

    async def _batch_item(
        self, item: BatchItem, semaphore: asyncio.Semaphore, deadline: float
    ) -> dict[str, object]:
        async with semaphore:
            if time.monotonic() >= deadline:
                return {
                    "id": item.id,
                    "status": "skipped",
                    "error": "Batch deadline expired",
                }
            cancelled = threading.Event()
            try:
                result = await self.local(
                    item.tool, item.arguments.model_dump(), cancel=cancelled
                )
            except (OSError, RuntimeError, ValueError) as exc:
                return {"id": item.id, "status": "error", "error": str(exc)[:256]}
            finally:
                cancelled.set()
            status = "ok" if result.get("ok", True) else "error"
            return {"id": item.id, "status": status, "data": result}

    async def python(
        self, request: ComposePython, *, cancel: threading.Event | None = None
    ) -> dict[str, object]:
        interrupted = threading.Event()

        def cancelled() -> bool:
            return interrupted.is_set() or (cancel is not None and cancel.is_set())

        async def initial() -> dict[str, object]:
            async with admission(self._orchestrations, cancelled) as admitted:
                if not admitted:
                    return cancelled_result()
                return await self._start_python_run(request, cancelled)

        return await settle(initial, interrupted)

    async def _start_python_run(
        self, request: ComposePython, cancelled: Callable[[], bool]
    ) -> dict[str, object]:
        token, run, code = await self.bridge.prepare(request)
        try:
            tool = PythonExecTool.bind(
                root=self.config.root,
                command_process_manager=self.runtime.manager,
                cancel_requested=lambda: cancelled() or run.cancelled.is_set(),
                default_exec_wait_ms=min(
                    self.config.default_yield_ms, self.config.max_remote_wait_ms
                ),
            ).parse_arguments(
                {
                    **request.model_dump(exclude={"managed_calls", "max_calls"}),
                    "code": code,
                }
            )
            result = await asyncio.to_thread(tool.execute)
        except BaseException:
            self.bridge.revoke(token)
            raise
        session = result.get("session_id")
        if isinstance(session, int) and result.get("running"):
            self._sessions[session] = token
            watcher: asyncio.Task[object] = asyncio.create_task(
                self._watch(session, token, run.deadline)
            )
            self._watchers.add(watcher)
            watcher.add_done_callback(self._watchers.discard)
        else:
            self.bridge.revoke(token)
        return result

    async def _watch(self, session: int, token: str, deadline: float) -> None:
        try:
            while time.monotonic() < deadline:
                if self.runtime.manager.snapshot(session).status != "running":
                    return
                await asyncio.sleep(0.1)
        except ValueError:
            pass
        finally:
            self.bridge.revoke(token)
            self._sessions.pop(session, None)

    async def close(self) -> None:
        await self.bridge.close()
        for task in self._watchers:
            task.cancel()
        if self._watchers:
            await asyncio.gather(*self._watchers, return_exceptions=True)
        self.store.close()
        self.transfers.close()
        self._patch_jobs.cleanup()


async def _await_batch_tasks(
    tasks: list[asyncio.Task[dict[str, object]]], *, timeout: float
) -> list[dict[str, object] | BaseException]:
    try:
        _done, pending = await asyncio.wait(tasks, timeout=timeout)
        for task in pending:
            task.cancel()
        return list(await asyncio.gather(*tasks, return_exceptions=True))
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
