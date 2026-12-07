"""Streamable HTTP MCP client."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import override

import httpx

from yoke._tls import tls_verification_enabled
from yoke.mcp.config import McpServerConfig
from yoke.mcp.session import (
    McpClientError,
    McpSession,
    build_rpc_notification,
    build_rpc_request,
    extract_rpc_result,
)


class StreamableHttpClient(McpSession):
    """Synchronous MCP client for the Streamable HTTP transport."""

    def __init__(
        self,
        server: McpServerConfig,
        *,
        root: Path,
        http_client: httpx.Client | None = None,
    ) -> None:
        super().__init__(server, root=root)
        if server.transport not in {"streamable-http", "http"}:
            raise McpClientError(
                f"StreamableHttpClient does not support transport `{server.transport}`"
            )
        if server.url is None:
            raise McpClientError("Missing MCP streamable-http url")
        self.url = server.url
        self._client = http_client or httpx.Client(
            timeout=server.tool_timeout_sec,
            transport=httpx.HTTPTransport(
                verify=server.verify and tls_verification_enabled()
            ),
        )
        self._owns_client = http_client is None
        self._session_id: str | None = None
        self._protocol_version: str | None = None

    @override
    def _after_initialize(self, result: dict[str, object]) -> None:
        version = result.get("protocolVersion")
        if isinstance(version, str) and version:
            self._protocol_version = version

    @override
    def _close_transport(self) -> None:
        """Terminate the remote session and close owned HTTP resources."""
        if self._session_id is not None:
            with suppress(httpx.HTTPError, OSError):
                self._client.delete(self.url, headers=self._headers())
        if self._owns_client:
            self._client.close()
        self._session_id = None
        self._protocol_version = None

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
        payload = build_rpc_request(self._allocate_id(), method, params)
        response_message = self._post_request(
            payload,
            timeout=timeout,
            cancel_requested=cancel_requested,
        )
        return extract_rpc_result(method, response_message)

    @override
    def notify(self, method: str, params: Mapping[str, object] | None = None) -> None:
        """Send one JSON-RPC notification."""
        payload = build_rpc_notification(method, params)
        response = self._client.post(
            self.url,
            json=payload,
            headers=self._headers(),
            timeout=self.server.tool_timeout_sec,
        )
        if response.status_code >= 400:
            raise McpClientError(
                f"MCP HTTP notification failed: {response.status_code} {response.reason_phrase}"
            )
        self._capture_session_id(response)

    def _post_request(
        self,
        payload: dict[str, object],
        *,
        timeout: float,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> dict[str, object]:
        with (
            self._client.stream(
                "POST",
                self.url,
                json=payload,
                headers=self._headers(),
                timeout=timeout,
            ) as response,
            _close_on_cancel(response, cancel_requested),
        ):
            if response.status_code >= 400:
                raise McpClientError(
                    "MCP HTTP request failed: "
                    f"{response.status_code} {response.reason_phrase}"
                )
            self._capture_session_id(response)
            content_type = (
                (response.headers.get("content-type") or "").split(";")[0].strip()
            )
            if content_type == "text/event-stream":
                return _wait_for_response_in_sse(
                    response.iter_lines(),
                    payload.get("id"),
                    cancel_requested=cancel_requested,
                    on_notification=self._handle_notification,
                )
            if content_type == "application/json":
                response.read()
                message = response.json()
                if not isinstance(message, dict):
                    raise McpClientError("MCP HTTP response is not a JSON object")
                return message
            raise McpClientError(
                f"MCP HTTP unexpected content-type: {content_type or 'missing'}"
            )

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if self.server.headers:
            headers.update(self.server.headers)
        if self._session_id is not None:
            headers["Mcp-Session-Id"] = self._session_id
        if self._protocol_version is not None:
            headers["MCP-Protocol-Version"] = self._protocol_version
        return headers

    def _capture_session_id(self, response: httpx.Response) -> None:
        session_id = response.headers.get("mcp-session-id")
        if isinstance(session_id, str) and session_id.strip():
            self._session_id = session_id.strip()

    def _handle_notification(self, message: dict[str, object]) -> None:
        if message.get("method") == "notifications/tools/list_changed":
            self._tools_changed = True


@contextmanager
def _close_on_cancel(
    response: httpx.Response, cancel_requested: Callable[[], bool] | None
) -> Generator[None]:
    if cancel_requested is None:
        yield
        return
    finished = threading.Event()

    def watch() -> None:
        while not finished.wait(0.005):
            if cancel_requested():
                response.close()
                return

    threading.Thread(target=watch, daemon=True).start()
    try:
        yield
    finally:
        finished.set()


def _wait_for_response_in_sse(
    lines: Iterable[str | bytes],
    expected_id: object,
    *,
    cancel_requested: Callable[[], bool] | None = None,
    on_notification: Callable[[dict[str, object]], None] | None = None,
) -> dict[str, object]:
    """Parse an SSE stream and return the JSON-RPC response matching expected_id."""
    for message in _iter_sse_events(lines, cancel_requested=cancel_requested):
        if on_notification is not None and "method" in message:
            on_notification(message)
        if _matches_response(message, expected_id):
            return message
    if cancel_requested is not None and cancel_requested():
        raise McpClientError("MCP HTTP request cancelled")
    raise McpClientError("MCP SSE stream ended without a matching JSON-RPC response")


def _iter_sse_events(
    lines: Iterable[str | bytes],
    *,
    cancel_requested: Callable[[], bool] | None = None,
) -> Iterator[dict[str, object]]:
    current_data: list[str] = []
    for raw_line in lines:
        if cancel_requested is not None and cancel_requested():
            raise McpClientError("MCP HTTP request cancelled")
        line = (
            raw_line.decode("utf-8", errors="replace")
            if isinstance(raw_line, bytes)
            else raw_line
        )
        if line == "":
            event = _parse_sse_event(current_data)
            current_data = []
            if event is not None:
                yield event
        elif line.startswith("data:"):
            data = line[5:]
            current_data.append(data.removeprefix(" "))
    event = _parse_sse_event(current_data)
    if event is not None:
        yield event


def _parse_sse_event(data_lines: list[str]) -> dict[str, object] | None:
    if not data_lines:
        return None
    try:
        message = json.loads("\n".join(data_lines))
    except json.JSONDecodeError:
        return None
    return message if isinstance(message, dict) else None


def _matches_response(message: dict[str, object], expected_id: object) -> bool:
    if "result" not in message and "error" not in message:
        return False
    return expected_id is None or message.get("id") == expected_id
