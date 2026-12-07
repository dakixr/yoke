"""Minimal synchronous MCP stdio client and transport factory."""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, override

from yoke.mcp.config import McpServerConfig
from yoke.mcp.environment import server_environment
from yoke.mcp.session import (
    JSON,
    McpClientError,
    McpSession,
    McpToolInfo,
    build_rpc_notification,
    build_rpc_request,
    extract_rpc_result,
)

if TYPE_CHECKING:
    from yoke.mcp.http_client import StreamableHttpClient as StreamableHttpClient


class StdioMcpClient(McpSession):
    """JSON-RPC MCP client for stdio servers."""

    def __init__(
        self,
        server: McpServerConfig,
        *,
        root: Path,
        base_environment: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(server, root=root)
        self.base_environment = base_environment
        self._process: subprocess.Popen[str] | None = None
        self._pending: dict[int, queue.Queue[dict[str, object]]] = {}
        self._pending_lock = threading.Lock()
        self._failure_message: str | None = None
        self._write_lock = threading.Lock()
        self._reader: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None
        self._closed = False

    @override
    def _open_transport(self) -> None:
        """Start the stdio process before the shared handshake."""
        if self._process is not None:
            return
        if self.server.command is None:
            raise McpClientError("Missing MCP stdio command")
        env = server_environment(self.server, self.base_environment)
        self._process = subprocess.Popen(
            [self.server.command, *self.server.args],
            cwd=str(self.server.cwd or self.root),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        self._closed = False
        with self._pending_lock:
            self._failure_message = None
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._stderr_reader = threading.Thread(target=self._drain_stderr, daemon=True)
        self._reader.start()
        self._stderr_reader.start()

    @override
    def request(
        self,
        method: str,
        params: Mapping[str, object] | None = None,
        *,
        timeout: float,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> dict[str, object]:
        """Send one JSON-RPC request and wait for a response."""
        request_id = self._allocate_id()
        response_queue: queue.Queue[dict[str, object]] = queue.Queue(maxsize=1)
        with self._pending_lock:
            if self._failure_message is not None:
                raise McpClientError(self._failure_message)
            self._pending[request_id] = response_queue
        try:
            self._send(build_rpc_request(request_id, method, params))
            response = self._await_response(
                request_id,
                method,
                response_queue,
                timeout=timeout,
                cancel_requested=cancel_requested,
            )
        finally:
            with self._pending_lock:
                self._pending.pop(request_id, None)
        return extract_rpc_result(method, response)

    def _await_response(
        self,
        request_id: int,
        method: str,
        response_queue: queue.Queue[dict[str, object]],
        *,
        timeout: float,
        cancel_requested: Callable[[], bool] | None,
    ) -> dict[str, object]:
        deadline = time.monotonic() + timeout
        while True:
            if cancel_requested is not None and cancel_requested():
                self.notify("notifications/cancelled", {"requestId": request_id})
                raise McpClientError(f"MCP request `{method}` cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise McpClientError(f"MCP request `{method}` timed out")
            try:
                return response_queue.get(timeout=min(0.01, remaining))
            except queue.Empty:
                continue

    @override
    def notify(self, method: str, params: Mapping[str, object] | None = None) -> None:
        self._send(build_rpc_notification(method, params))

    @override
    def _close_transport(self) -> None:
        self._closed = True
        process = self._process
        self._process = None
        if process is None:
            return
        self._fail_pending("MCP client closed")
        self._terminate_process(process)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
        for thread in (self._reader, self._stderr_reader):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=1)

    @staticmethod
    def _terminate_process(process: subprocess.Popen[str]) -> None:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def _send(self, payload: Mapping[str, object]) -> None:
        process = self._process
        if process is None or process.stdin is None or process.poll() is not None:
            raise McpClientError("MCP server is not running")
        line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n"
        with self._write_lock:
            process.stdin.write(line)
            process.stdin.flush()

    def _read_loop(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        try:
            while not self._closed:
                line = process.stdout.readline()
                if not line:
                    break
                with suppress(json.JSONDecodeError):
                    message = json.loads(line)
                    if isinstance(message, dict):
                        self._handle_message(message)
        finally:
            self._fail_pending("MCP server stopped")

    def _drain_stderr(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        for _line in process.stderr:
            if self._closed:
                break

    def _fail_pending(self, message: str) -> None:
        response: dict[str, object] = {"error": {"message": message}}
        with self._pending_lock:
            self._failure_message = message
            pending_requests = list(self._pending.values())
            self._pending.clear()
        for pending in pending_requests:
            with suppress(queue.Full):
                pending.put_nowait(response)

    def _handle_message(self, message: dict[str, object]) -> None:
        message_id = message.get("id")
        if message_id is not None and ("result" in message or "error" in message):
            self._deliver_response(message_id, message)
            return
        method = message.get("method")
        if not isinstance(method, str):
            return
        if message_id is not None:
            self._handle_server_request(message_id, method)
        elif method == "notifications/tools/list_changed":
            self._tools_changed = True

    def _deliver_response(self, message_id: object, message: dict[str, object]) -> None:
        if not isinstance(message_id, int):
            return
        with self._pending_lock:
            pending = self._pending.get(message_id)
        if pending is not None:
            with suppress(queue.Full):
                pending.put_nowait(message)

    def _handle_server_request(self, message_id: object, method: str) -> None:
        if method == "roots/list":
            root_entry = {
                "uri": self.root.as_uri(),
                "name": self.root.name or str(self.root),
            }
            self._send(
                {"jsonrpc": "2.0", "id": message_id, "result": {"roots": [root_entry]}}
            )
            return
        if method == "ping":
            self._send({"jsonrpc": "2.0", "id": message_id, "result": {}})
            return
        self._send(
            {
                "jsonrpc": "2.0",
                "id": message_id,
                "error": {
                    "code": -32601,
                    "message": f"Unsupported MCP request: {method}",
                },
            }
        )


class McpClient(Protocol):
    """Protocol shared by stdio and Streamable HTTP MCP clients."""

    server_instructions: str | None

    def list_tools(self, *, force: bool = ...) -> tuple[McpToolInfo, ...]: ...

    def call_tool(
        self,
        name: str,
        arguments: Mapping[str, object],
        *,
        cancel_requested: Callable[[], bool] | None = ...,
    ) -> dict[str, object]: ...

    def close(self) -> None: ...


def __getattr__(name: str) -> object:
    """Keep the historical HTTP-client import without an import cycle."""
    if name == "StreamableHttpClient":
        from yoke.mcp.http_client import StreamableHttpClient

        return StreamableHttpClient
    raise AttributeError(name)


def create_mcp_client(
    server: McpServerConfig,
    *,
    root: Path,
    base_environment: Mapping[str, str] | None = None,
) -> McpClient:
    """Create the appropriate MCP client for the server's transport."""
    if server.transport == "stdio":
        return StdioMcpClient(server, root=root, base_environment=base_environment)
    if server.transport in {"streamable-http", "http"}:
        from yoke.mcp.http_client import StreamableHttpClient

        return StreamableHttpClient(server, root=root)
    raise McpClientError(f"MCP transport `{server.transport}` is not supported yet")


__all__ = [
    "JSON",
    "McpClient",
    "McpClientError",
    "McpToolInfo",
    "StdioMcpClient",
    "StreamableHttpClient",
    "create_mcp_client",
]
