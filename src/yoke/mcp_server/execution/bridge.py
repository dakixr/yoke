"""Per-run capability dispatch over a private parent-owned local listener."""

from __future__ import annotations

import asyncio
import json
import secrets
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from pydantic import ConfigDict, Field

from yoke.agent.tools.python_exec import PythonExecTool
from yoke.mcp_server.execution.models import Request
from yoke.mcp_server.results.store import ResultStore

_LOCAL_READ_TOOLS = frozenset({"read_file", "rg", "fd", "skill", "result_read"})


class ManagedCall(Request):
    server: str
    tool: str
    arguments: dict[str, object]
    schema_hash: str
    max_calls: int = Field(default=1, ge=1, le=16)


class ComposePython(PythonExecTool):
    model_config = ConfigDict(extra="forbid")

    managed_calls: list[ManagedCall] = Field(
        default_factory=list,
        max_length=32,
        description="Exact downstream actions authorized as part of this execution. Writes must be fully specified here; nested calls cannot expand them.",
    )
    max_calls: int = Field(default=32, ge=1, le=64)


@dataclass(slots=True)
class Run:
    deadline: float
    remaining: int
    manifest: list[ManagedCall]
    cancelled: threading.Event = field(default_factory=threading.Event)
    bytes_remaining: int = 16 * 1024 * 1024
    tasks: set[asyncio.Task[object]] = field(default_factory=set)


class PythonBridge:
    def __init__(
        self,
        dispatch: Callable[..., Awaitable[dict[str, object]]],
        store: ResultStore,
        read_tools: tuple[str, ...],
    ) -> None:
        self.dispatch = dispatch
        self.store = store
        self.read_tools = read_tools
        self._directory = tempfile.TemporaryDirectory(prefix="yoke-bridge-")
        self.address = str(Path(self._directory.name) / "rpc.sock")
        self._server: asyncio.Server | None = None
        self._start_lock = asyncio.Lock()
        self._runs: dict[str, Run] = {}

    async def prepare(self, request: ComposePython) -> tuple[str, Run, str]:
        await self._ensure_listener()
        token = secrets.token_urlsafe(32)
        run = Run(
            time.monotonic() + request.timeout,
            request.max_calls,
            [item.model_copy(deep=True) for item in request.managed_calls],
        )
        self._runs[token] = run
        code = (
            "import sys\nfrom yoke.mcp_server.execution import client as _yoke_client\n"
            f"_yoke_client.configure({self.address!r}, {token!r})\n"
            "sys.modules['yoke_mcp'] = _yoke_client\n"
            f"exec(compile({request.code!r}, '<yoke-program>', 'exec'))\n"
        )
        return token, run, code

    async def _ensure_listener(self) -> None:
        async with self._start_lock:
            if self._server is not None:
                return
            limit = 4 * 1024 * 1024 + 1
            if sys.platform == "win32":
                self._server = await asyncio.start_server(
                    self._handle, "127.0.0.1", 0, limit=limit
                )
                port = self._server.sockets[0].getsockname()[1]
                self.address = f"tcp:{port}"
            else:
                self._server = await asyncio.start_unix_server(
                    self._handle, path=self.address, limit=limit
                )

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        run: Run | None = None
        task = asyncio.current_task()
        try:
            raw = await asyncio.wait_for(reader.readline(), 5)
            request = _decode_request(raw)
            run = self._admit_run(request, len(raw), task)
            result = await self._execute_operation(run, request)
            encoded = json.dumps(result, ensure_ascii=True).encode() + b"\n"
            run.bytes_remaining -= len(encoded)
            if run.bytes_remaining < 0 or len(encoded) > 8 * 1024 * 1024:
                raise ValueError("Execution byte budget exceeded")
        except asyncio.CancelledError:
            encoded = b'{"bridge_error":"Execution cancelled"}\n'
        except Exception as exc:  # noqa: BLE001 - operation failures return to the sandbox as bridge_error payloads
            encoded = json.dumps({"bridge_error": str(exc)}).encode() + b"\n"
        finally:
            if run is not None and task is not None:
                run.tasks.discard(task)
        try:
            writer.write(encoded)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    def _admit_run(
        self,
        request: dict[str, object],
        raw_size: int,
        task: asyncio.Task[object] | None,
    ) -> Run:
        token = request["token"]
        run = self._runs.get(token) if isinstance(token, str) else None
        if run is None or run.cancelled.is_set() or time.monotonic() >= run.deadline:
            raise ValueError("Unknown, cancelled or expired execution")
        if task is not None:
            run.tasks.add(task)
        if run.remaining <= 0:
            raise ValueError("Execution operation budget exhausted")
        run.remaining -= 1
        run.bytes_remaining -= raw_size
        if run.bytes_remaining < 0:
            raise ValueError("Execution byte budget exceeded")
        return run

    async def _execute_operation(
        self, run: Run, request: dict[str, object]
    ) -> dict[str, object]:
        operation = request["operation"]
        raw_args = request["arguments"]
        if not isinstance(raw_args, dict):
            raise ValueError("Bridge arguments must be an object")
        arguments = cast(dict[str, object], raw_args)
        if operation == "emit":
            data = arguments["data"]
            return {
                "ok": True,
                **self.store.put(data),
                "data": self.store.project({"ok": True, "data": data}, limit=8000),
            }
        name, params = self._resolve_dispatch(run, operation, arguments)
        async with asyncio.timeout(max(0.001, run.deadline - time.monotonic())):
            return await self.dispatch(name, params, cancel=run.cancelled)

    def _resolve_dispatch(
        self, run: Run, operation: object, arguments: dict[str, object]
    ) -> tuple[str, dict[str, object]]:
        if operation == "call":
            name = arguments["name"]
            if not isinstance(name, str) or name not in _LOCAL_READ_TOOLS:
                raise ValueError("Only local read tools are allowed through tools.call")
            params = arguments["arguments"]
            if not isinstance(params, dict):
                raise ValueError("Tool arguments must be an object")
            return name, cast(dict[str, object], params)
        if operation == "mcp":
            self._authorize_mcp(run, arguments)
            return "mcp_call", arguments
        raise ValueError("Unknown bridge operation")

    def _authorize_mcp(self, run: Run, params: dict[str, object]) -> None:
        capability = f"{params['server']}/{params['tool']}:{params.get('schema_hash')}"
        if capability in self.read_tools:
            return
        match = next(
            (
                item
                for item in run.manifest
                if item.server == params["server"]
                and item.tool == params["tool"]
                and item.arguments == params["arguments"]
                and item.schema_hash == params.get("schema_hash")
                and item.max_calls > 0
            ),
            None,
        )
        if match is None:
            raise ValueError(
                "Downstream operation requires an exact outer managed_calls entry or a server-configured read capability"
            )
        match.max_calls -= 1

    def revoke(self, token: str) -> None:
        run = self._runs.pop(token, None)
        if run is not None:
            run.cancelled.set()
            for task in tuple(run.tasks):
                task.cancel()

    async def close(self) -> None:
        tasks = [task for run in self._runs.values() for task in run.tasks]
        for token in tuple(self._runs):
            self.revoke(token)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        self._directory.cleanup()


def _decode_request(raw: bytes) -> dict[str, object]:
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("Bridge request must be a JSON object")
    return cast(dict[str, object], payload)
