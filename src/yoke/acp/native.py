"""HTTP client for the process-wide Yoke runtime used by the ACP adapter."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable, Mapping
from time import monotonic
from urllib.parse import quote

import httpx
from acp import RequestError

from yoke._json import is_json_dict, is_mapping
from yoke.acp.agent_monitor import AgentMonitor
from yoke.acp.observation.errors import NativeHttpError, native_request_failure
from yoke.acp.observation.hub import NativeEventHub
from yoke.acp.process_monitor import ProcessMonitor
from yoke.acp.prompting import DecodedPrompt
from yoke.acp.state import ActiveTurn
from yoke.daemon.transport import Endpoint, TcpEndpoint
from yoke.daemon.uds import async_unix_transport

type QueryParams = Mapping[str, str | int | float | bool | None]

type Emit = Callable[[str, dict[str, object]], Awaitable[None]]

# Uvicorn closes idle keep-alive connections after 5 seconds. Expire pooled
# connections sooner so a request never reuses a socket the server is closing.
NATIVE_KEEPALIVE_EXPIRY_SECONDS = 2.0


def fail(message: str) -> RequestError:
    """Build a sanitized ACP server error."""
    return RequestError(-32001, message)


def object_field(data: Mapping[str, object], key: str) -> Mapping[str, object]:
    """Return a required nested JSON object from native response data."""
    value = data[key]
    if not is_mapping(value):
        raise fail(f"Native response field {key!r} is not an object")
    return value


class NativeStreamResync(RequestError):
    """The bounded event stream has a gap and must reopen before catch-up."""

    def __init__(self) -> None:
        super().__init__(-32001, "Native event stream requires resync")


def _extract_answers(
    messages: list[dict[str, object]], input_id: str, *, continuation: bool
) -> tuple[list[dict[str, object]], list[tuple[str, str]]]:
    found = False
    tool_calls: list[dict[str, object]] = []
    answers: list[tuple[str, str]] = []
    for message in messages:
        if continuation:
            found = message.get("inputID") == input_id
        msg_type = message.get("type")
        if msg_type == "user":
            if found:
                break
            found = message.get("inputID") == input_id
        elif found and msg_type == "assistant":
            if message.get("inputID") not in (None, input_id):
                break  # A later promptless turn is not this prompt's answer.
            raw_calls = message.get("toolCalls")
            if isinstance(raw_calls, list):
                tool_calls.extend(c for c in raw_calls if is_json_dict(c))
            if message.get("phase") != "commentary" and not raw_calls:
                answers.extend(_text_blocks(message))
    return tool_calls, answers


def _text_blocks(message: Mapping[str, object]) -> list[tuple[str, str]]:
    raw_content = message.get("content")
    if not isinstance(raw_content, list):
        return []
    message_id = str(message["id"])
    result: list[tuple[str, str]] = []
    for block in raw_content:
        if not is_mapping(block) or block.get("type") != "text":
            raise fail("Native answer contains unsupported non-text content")
        result.append((message_id, str(block["text"])))
    return result


class NativeClient:
    """Small client for the native Yoke HTTP session API."""

    def __init__(self, url: str, token: str | None, *, uds: str | None = None) -> None:
        """Connect over TCP with a bearer token, or over the daemon socket *uds*.

        The daemon authorizes socket peers by uid, so *token* may be ``None``.
        """
        limits = httpx.Limits(keepalive_expiry=NATIVE_KEEPALIVE_EXPIRY_SECONDS)
        self.http = httpx.AsyncClient(
            base_url=url.rstrip("/") + "/api/v1/",
            headers={"Authorization": "Bearer " + token} if token else None,
            timeout=35,
            limits=limits,
            transport=(async_unix_transport(uds, limits=limits) if uds else None),
            trust_env=False,
            follow_redirects=False,
        )
        self.event_hub = NativeEventHub(self)
        self.process_monitor = ProcessMonitor(self)
        self.agent_monitor = AgentMonitor(self)

    def use_daemon_endpoint(self, endpoint: Endpoint) -> None:
        """Refresh Windows requests and SSE after discovery rotates the token."""
        if isinstance(endpoint, TcpEndpoint):
            self.http.base_url = f"http://127.0.0.1:{endpoint.port}/api/v1/"
            self.http.headers["Authorization"] = f"Bearer {endpoint.token}"

    async def hold_lease(self) -> None:
        """Hold the contacted daemon alive, including for explicit HTTP URLs."""
        while True:
            try:
                async with self.http.stream(
                    "GET",
                    "daemon/lease",
                    params={"client": "acp", "pid": str(os.getpid())},
                    timeout=httpx.Timeout(10.0, read=None),
                ) as stream:
                    stream.raise_for_status()
                    async for line in stream.aiter_lines():
                        if (
                            line.startswith("data: ")
                            and json.loads(line[6:]).get("reason") == "stop"
                        ):
                            return
            except (httpx.HTTPError, ValueError):
                pass
            await asyncio.sleep(0.5)

    @staticmethod
    def path(session_id: str, suffix: str = "") -> str:
        return "session/" + quote(session_id, safe="") + suffix

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self.agent_monitor.close()
        await self.process_monitor.close()
        await self.event_hub.close()
        await self.http.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: QueryParams | None = None,
        json: object | None = None,
        files: Mapping[str, tuple[str, bytes, str]] | None = None,
    ) -> dict[str, object]:
        """Run one native request without exposing response bodies in failures."""
        started = monotonic()
        try:
            response = await self.http.request(
                method, path, params=params, json=json, files=files
            )
            if response.is_error:
                raise NativeHttpError(response.status_code)
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("Expected JSON object")
            return payload
        except RequestError:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            raise native_request_failure(
                exc, method=method, path=path, elapsed=monotonic() - started
            ) from None

    async def data(
        self,
        method: str,
        path: str,
        *,
        params: QueryParams | None = None,
        json: object | None = None,
        files: Mapping[str, tuple[str, bytes, str]] | None = None,
    ) -> object:
        """Return the standard native response data member."""
        result = await self.request(method, path, params=params, json=json, files=files)
        if "data" not in result:
            raise fail("Native response is missing data")
        return result["data"]

    async def record(
        self,
        method: str,
        path: str,
        *,
        params: QueryParams | None = None,
        json: object | None = None,
        files: Mapping[str, tuple[str, bytes, str]] | None = None,
    ) -> Mapping[str, object]:
        """Return a native data member that must be a JSON object."""
        data = await self.data(method, path, params=params, json=json, files=files)
        if not is_mapping(data):
            raise fail("Native response data is not an object")
        return data

    async def drained(self, session_id: str, timeout_ms: int = 30_000) -> None:
        """Require physical worker and owned-cleanup completion."""
        status = await self.data(
            "POST", self.path(session_id, f"/drain?timeoutMs={timeout_ms}")
        )
        if (
            not isinstance(status, Mapping)
            or status.get("drained") is not True
            or status.get("activeWorkers") != 0
        ):
            raise fail("Native workers have not drained; completion is unconfirmed")

    async def assert_idle(self, session_id: str) -> None:
        """Require logical idleness and physical worker completion."""
        status = await self.data("POST", self.path(session_id, "/wait?timeoutMs=1"))
        if not isinstance(status, Mapping) or status.get("state") not in (
            "idle",
            "error",
        ):
            raise fail("Native session already has active work")
        await self.drained(session_id, 1)

    async def skills(self, directory: str) -> list[dict[str, object]]:
        """Read the workspace skill catalog through the native authority."""
        result = await self.request("GET", "skill", params={"directory": directory})
        items = result.get("data")
        if not isinstance(items, list):
            raise fail("Native skill catalog is invalid")
        typed: list[dict[str, object]] = []
        for item in items:
            if not is_json_dict(item):
                raise fail("Native skill catalog is invalid")
            typed.append(item)
        return typed

    async def messages(self, session_id: str) -> list[dict[str, object]]:
        """Read all persisted native messages in chronological order."""
        result: list[dict[str, object]] = []
        cursor: str | None = None
        while True:
            params: dict[str, str | int] = {"order": "asc", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            page = await self.request(
                "GET", self.path(session_id, "/message"), params=params
            )
            page_data = page["data"]
            if isinstance(page_data, list):
                result.extend(item for item in page_data if is_json_dict(item))
            cursor_info = page.get("cursor")
            next_cursor = (
                cursor_info.get("next") if isinstance(cursor_info, Mapping) else None
            )
            cursor = next_cursor if isinstance(next_cursor, str) else None
            if not cursor:
                return result

    async def events(
        self,
        queue: asyncio.Queue[dict[str, object]],
        ready: asyncio.Event,
    ) -> None:
        """Copy the native SSE stream into a bounded local queue."""
        try:
            async with self.http.stream(
                "GET", "event", timeout=httpx.Timeout(35, read=None)
            ) as response:
                if response.status_code != 200:
                    raise fail(f"Native event HTTP error {response.status_code}")
                await self._read_sse(response, queue, ready)
            raise fail("Native event stream disconnected")
        except RequestError:
            raise
        except asyncio.QueueFull:
            raise NativeStreamResync() from None
        except Exception:  # noqa: BLE001 - every stream failure becomes one sanitized disconnect error
            raise fail(
                "Native event stream disconnected, invalid, or overflowed"
            ) from None
        finally:
            ready.set()

    @staticmethod
    async def _read_sse(
        response: httpx.Response,
        queue: asyncio.Queue[dict[str, object]],
        ready: asyncio.Event,
    ) -> None:
        data: list[str] = []
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
            elif not line and data:
                event = json.loads("\n".join(data))
                data.clear()
                event_type = event["type"]
                if event_type == "server.connected":
                    ready.set()
                elif event_type == "server.resyncRequired":
                    raise NativeStreamResync()
                else:
                    queue.put_nowait(event)

    async def final_answer(
        self, session_id: str, input_id: str, emit: Emit, *, continuation: bool = False
    ) -> None:
        """Emit the persisted final assistant text for one admitted input."""
        tool_calls, answers = _extract_answers(
            await self.messages(session_id), input_id, continuation=continuation
        )
        for call in tool_calls:
            await emit("session.tool.reconcile", call)
        if not any(text.strip() for _, text in answers):
            raise fail("Native settlement has no persisted final answer")
        for message_id, text in answers:
            await emit("answer", {"messageID": message_id, "content": text})

    async def cancel_input(self, session_id: str, input_id: str) -> dict[str, object]:
        """Cancel only this input; settlement wins a simultaneous cancel."""
        path = self.path(session_id, "/input/" + quote(input_id, safe=""))
        try:
            result = await self.data("POST", path + "/cancel")
        except NativeHttpError as error:
            if error.status != 409:
                raise
            result = await self.data("GET", path)
        if not is_json_dict(result):
            raise fail("Native cancel response is invalid")
        return result

    async def turn(
        self,
        session_id: str,
        prompt: str | DecodedPrompt,
        input_id: str,
        work: ActiveTurn,
        emit: Emit,
    ) -> str:
        from yoke.acp.input_turn import InputTurn

        if isinstance(prompt, DecodedPrompt):
            turn = InputTurn(
                self,
                attachments=prompt.attachments,
                continuation=prompt.continuation,
            )
            text = prompt.text
        else:
            turn = InputTurn(self)
            text = prompt
        return await turn.run(session_id, text, input_id, work, emit)
