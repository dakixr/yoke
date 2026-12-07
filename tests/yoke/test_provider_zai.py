from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import httpx
import pytest

from yoke.agent.models import Message, ToolCall, ToolFunction
from yoke.ai.providers.base import (
    ProviderError,
    ProviderRateLimitError,
    ProviderServerError,
)
from yoke.ai.providers.plugins import ProviderPluginContext
from yoke.ai.providers.zai import ZAIConfig, ZAIProvider, register_provider


def _sse_response(
    *,
    content: str | None = None,
    reasoning_content: str | None = None,
    tool_call: dict[str, object] | None = None,
    finish_reason: str = "stop",
) -> httpx.Response:
    """Build a minimal SSE chat-completion stream response for tests."""
    chunks = []
    if reasoning_content is not None:
        chunks.append(
            {"choices": [{"delta": {"reasoning_content": reasoning_content}}]}
        )
    if tool_call is not None:
        chunks.append({"choices": [{"delta": {"tool_calls": [tool_call]}}]})
    if content is not None:
        chunks.append({"choices": [{"delta": {"content": content}}]})
    chunks.append({"choices": [{"delta": {}, "finish_reason": finish_reason}]})
    body = (
        "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
        + "data: [DONE]\n\n"
    )
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=body,
    )


def test_zai_register_provider_honors_context_reasoning_effort() -> None:
    provider = register_provider(
        ProviderPluginContext(
            name="zai",
            home=Path("unused-home"),
            env={"ZAI_API_KEY": "test"},
            model="glm-5.3-flash",
            reasoning_effort="high",
        )
    )

    try:
        assert provider.config.reasoning_effort == "high"
    finally:
        provider.close()


def test_zai_stream_preserves_text_with_malformed_tool_call() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        chunk = {"choices": [{"delta": {"content": "answer", "tool_calls": [None]}}]}
        return httpx.Response(
            200, content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n"
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = ZAIProvider(ZAIConfig(api_key="test"), http_client=client)
        result = provider.complete([Message.user("hello")], [])

    assert result.content == "answer"
    assert result.tool_calls == []


@pytest.mark.parametrize(
    ("status", "error_type", "message"),
    [
        (429, ProviderRateLimitError, "ZAI request failed after 3 attempts: try later"),
        (503, ProviderServerError, "ZAI request failed after 3 attempts: try later"),
        (None, ProviderError, "ZAI request timed out after 3 attempts."),
    ],
)
def test_zai_exhausted_retries_report_attempt_count(
    status: int | None, error_type: type[ProviderError], message: str
) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if status is None:
            raise httpx.ReadTimeout("no bytes", request=request)
        return httpx.Response(status, json={"message": "try later"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = ZAIProvider(
            ZAIConfig(api_key="test", max_retries=2),
            http_client=client,
            sleep=lambda _delay: None,
        )
        with pytest.raises(error_type) as caught:
            provider.complete([Message.user("hello")], [])

    assert attempts == 3
    assert str(caught.value) == message


def test_zai_provider_sends_thinking_object_for_selected_effort() -> None:
    captured: dict[str, dict[str, object]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content.decode("utf-8"))
        return _sse_response(content="done")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ZAIProvider(
        ZAIConfig(api_key="test", reasoning_effort="max"),
        http_client=client,
    )

    provider.complete([Message.user("hello")], [])

    assert captured["payload"] == {
        "model": "glm-5.3-flash",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
        "thinking": {"type": "enabled", "clear_thinking": True},
        "reasoning_effort": "max",
    }


def test_zai_glm_54_sends_selected_reasoning_effort() -> None:
    captured: dict[str, dict[str, object]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content.decode("utf-8"))
        return _sse_response(content="done")

    provider = ZAIProvider(
        ZAIConfig(api_key="test", model="glm-5.4", reasoning_effort="high"),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    try:
        model_info = next(m for m in provider.list_models() if m.id == "glm-5.4")
        assert model_info.supports_image_inputs is True
        provider.complete([Message.user("hello")], [])
    finally:
        provider.close()

    assert captured["payload"] == {
        "model": "glm-5.4",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
        "thinking": {"type": "enabled", "clear_thinking": True},
        "reasoning_effort": "high",
    }


def test_zai_glm_flash_sends_selected_reasoning_effort() -> None:
    captured: dict[str, dict[str, object]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content.decode("utf-8"))
        return _sse_response(content="done")

    provider = ZAIProvider(
        ZAIConfig(api_key="test", model="glm-5.3-flash", reasoning_effort="high"),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    try:
        provider.complete([Message.user("hello")], [])
    finally:
        provider.close()

    assert captured["payload"] == {
        "model": "glm-5.3-flash",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
        "thinking": {"type": "enabled", "clear_thinking": True},
        "reasoning_effort": "high",
    }


def test_zai_glm_53_flash_serializes_image_inputs() -> None:
    captured: dict[str, dict[str, object]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content.decode("utf-8"))
        return _sse_response(content="turtle")

    provider = ZAIProvider(
        ZAIConfig(
            api_key="test",
            model="glm-5.3-flash",
            reasoning_effort="low",
        ),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    try:
        provider.complete(
            [
                Message.user(
                    [
                        {"type": "text", "text": "What animal is shown?"},
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,AAAA"},
                            "detail": "high",
                        },
                    ]
                )
            ],
            [],
        )
    finally:
        provider.close()

    assert captured["payload"]["messages"] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "What animal is shown?"},
                {"type": "text", "text": "<image>"},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": "data:image/png;base64,AAAA",
                        "detail": "high",
                    },
                },
                {"type": "text", "text": "</image>"},
            ],
        }
    ]


def test_zai_provider_preserves_structured_tool_history() -> None:
    captured: dict[str, dict[str, object]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content.decode("utf-8"))
        return _sse_response(content="done")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ZAIProvider(ZAIConfig(api_key="test"), http_client=client)
    assistant = Message(
        role="assistant",
        content="",
        tool_calls=[
            ToolCall(
                id="call_1",
                type="function",
                function=ToolFunction(name="read", arguments='{"path":"README.md"}'),
            )
        ],
    )

    provider.complete(
        [Message.user("read the file"), assistant, Message.tool("call_1", "ok")],
        [],
    )

    assert captured["payload"]["messages"] == [
        {"role": "user", "content": "read the file"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read", "arguments": '{"path":"README.md"}'},
                }
            ],
        },
        {"role": "tool", "content": "ok", "tool_call_id": "call_1"},
    ]


def test_zai_provider_normalizes_stale_reasoning_effort_on_construction() -> None:
    provider = ZAIProvider(ZAIConfig(api_key="test", reasoning_effort="medium"))

    try:
        assert provider.config.model == "glm-5.3-flash"
        assert provider.config.reasoning_effort == "max"
    finally:
        provider.close()


def test_zai_set_model_uses_supported_effort_or_model_default() -> None:
    provider = ZAIProvider(ZAIConfig(api_key="test", reasoning_effort="none"))

    try:
        provider.set_model("glm-5.3-flash", reasoning_effort="high")
        assert provider.config.model == "glm-5.3-flash"
        assert provider.config.reasoning_effort == "high"

        provider.set_model("glm-5.3-flash", reasoning_effort="low")
        assert provider.config.reasoning_effort == "low"

        provider.set_model("glm-5.3-flash", reasoning_effort="none")
        assert provider.config.reasoning_effort == "max"
    finally:
        provider.close()


def test_zai_provider_parses_reasoning_content_from_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _sse_response(
            content="done",
            reasoning_content="let me think about it",
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ZAIProvider(ZAIConfig(api_key="test"), http_client=client)

    message = provider.complete([Message.user("hello")], [])

    assert message.reasoning_content == "let me think about it"
    provider.close()


def test_zai_provider_does_not_replay_reasoning_content_on_next_request() -> None:
    captured: dict[str, dict[str, object]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content.decode("utf-8"))
        return _sse_response(
            content="done",
            reasoning_content="prior reasoning",
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ZAIProvider(ZAIConfig(api_key="test"), http_client=client)

    first = provider.complete([Message.user("hello")], [])
    provider.complete([Message.user("hello"), first], [])

    messages = cast(list[dict[str, object]], captured["payload"]["messages"])
    assert "reasoning_content" not in messages[1]
    provider.close()


def test_zai_provider_assembles_streaming_tool_calls() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _sse_response(
            tool_call={
                "id": "call_1",
                "index": 0,
                "type": "function",
                "function": {"name": "read", "arguments": '{"path":"README.md"}'},
            },
            finish_reason="tool_calls",
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ZAIProvider(ZAIConfig(api_key="test"), http_client=client)

    message = provider.complete([Message.user("read the file")], [])
    provider.close()

    assert message.content is None
    assert len(message.tool_calls) == 1
    tool_call = message.tool_calls[0]
    assert tool_call.id == "call_1"
    assert tool_call.function.name == "read"
    assert tool_call.function.arguments == '{"path":"README.md"}'


def test_zai_message_recovery_resends_with_zero_retry_budget() -> None:
    payloads: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content.decode("utf-8")))
        if len(payloads) == 1:
            return httpx.Response(
                400,
                json={"error": {"message": "messages parameter is illegal"}},
            )
        return _sse_response(content="recovered")

    provider = ZAIProvider(
        ZAIConfig(api_key="test", max_retries=0),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    messages = [
        Message.user("read"),
        Message(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(
                    id="call-1",
                    type="function",
                    function=ToolFunction(name="read", arguments='{"path":"x"}'),
                )
            ],
        ),
        Message.tool("call-1", "content"),
    ]

    try:
        response = provider.complete(messages, [])
    finally:
        provider.close()

    assert response.text_content() == "recovered"
    assert len(payloads) == 2
    assert payloads[0]["messages"] != payloads[1]["messages"]


@pytest.mark.parametrize(
    ("failure", "expected_delay"), [("idle_timeout", 0.01), ("rate_limit", 0.0)]
)
def test_zai_provider_retries_transient_failure(
    failure: str, expected_delay: float
) -> None:
    attempts = 0
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if failure == "idle_timeout":
                raise httpx.ReadTimeout("stream idle timeout simulated")
            return httpx.Response(
                429, headers={"Retry-After": "0"}, json={"error": "retry now"}
            )
        return _sse_response(content="done")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = ZAIProvider(
            ZAIConfig(
                api_key="test",
                read_idle_timeout_seconds=0.2,
                max_retries=1,
                retry_backoff_seconds=0.01,
            ),
            http_client=client,
            sleep=delays.append,
        )
        message = provider.complete([Message.user("hello")], [])

    assert attempts == 2
    assert message.content == "done"
    assert len(delays) == 1
    assert expected_delay <= delays[0] <= expected_delay * 1.1


def test_zai_provider_raises_on_empty_streaming_completion() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"data: [DONE]\n\n",
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ZAIProvider(ZAIConfig(api_key="test"), http_client=client)

    with pytest.raises(ProviderError):
        provider.complete([Message.user("hello")], [])
    provider.close()
