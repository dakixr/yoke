"""Small stateless client for OpenAI-compatible Responses APIs."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

import httpx

from yoke._json import is_json_dict, is_json_list
from yoke.agent.models import Message, ToolCall, ToolFunction
from yoke.ai.providers.base import ProviderError
from yoke.ai.providers.http_retry import (
    HTTPRetryPolicy,
    post_response,
    response_error,
    run_with_retry,
)
from yoke.ai.providers.openai_compat.events import emit_recovery_event
from yoke.ai.providers.responses.messages import (
    convert_responses_messages,
    convert_responses_tools,
)
from yoke.ai.providers.usage import parse_token_usage


@dataclass(frozen=True, slots=True)
class ResponsesRequestConfig:
    """Transport and model parameters for one stateless Responses API request."""

    client: httpx.Client
    url: str
    api_key: str
    provider_name: str
    model: str
    reasoning_effort: str | None = None
    max_output_tokens: int | None = None
    max_retries: int = 0
    retry_backoff_seconds: float = 1.0
    max_retry_backoff_seconds: float = 10.0
    request_headers: Mapping[str, str] | None = None
    get_client: Callable[[], httpx.Client] | None = None
    reset_client: Callable[[], None] | None = None


def complete_response(
    config: ResponsesRequestConfig,
    messages: list[Message],
    tools: list[dict[str, object]],
    *,
    cancel_requested: Callable[[], bool],
    sleep: Callable[[float], None],
) -> Message:
    """Send a non-streaming Responses API request and normalize its output."""
    payload = _request_payload(config, messages, tools)
    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
        **(config.request_headers or {}),
    }

    def attempt(number: int) -> Message:
        active_client = (
            config.get_client() if config.get_client is not None else config.client
        )
        response = post_response(
            active_client, config.url, json=payload, headers=headers
        )
        error = response_error(response, prefix=config.provider_name)
        if error is not None:
            raise error
        message = _parse_response_message(
            response, provider_name=config.provider_name, model=config.model
        )
        emit_recovery_event(
            provider_name=config.provider_name, model_id=config.model, attempts=number
        )
        return message

    policy = HTTPRetryPolicy(
        config.provider_name,
        config.model,
        config.max_retries,
        config.retry_backoff_seconds,
        config.max_retry_backoff_seconds,
        prefix=config.provider_name,
        check_timeout_cancel=False,
        reset_client=config.reset_client,
    )
    return run_with_retry(
        attempt,
        lambda error, number: policy.classify(
            error, number, cancel_requested=cancel_requested
        ),
        max_retries=config.max_retries,
        cancel_requested=cancel_requested,
        sleep=sleep,
    )


def _request_payload(
    config: ResponsesRequestConfig,
    messages: list[Message],
    tools: list[dict[str, object]],
) -> dict[str, object]:
    instructions, input_items = convert_responses_messages(
        messages,
        codex_repair=False,
        inline_later_system=False,
        include_image_detail=True,
    )
    payload: dict[str, object] = {
        "model": config.model,
        "input": input_items,
        "store": False,
        "parallel_tool_calls": False,
    }
    if instructions:
        payload["instructions"] = instructions
    if tools:
        payload["tools"] = convert_responses_tools(tools)
        payload["tool_choice"] = "auto"
    if config.max_output_tokens is not None:
        payload["max_output_tokens"] = config.max_output_tokens
    if config.reasoning_effort is not None:
        payload["reasoning"] = {
            "effort": config.reasoning_effort,
            "summary": "auto",
            "context": "all_turns",
        }
    return payload


def _parse_response_message(
    response: httpx.Response, *, provider_name: str, model: str
) -> Message:
    try:
        raw = response.json()
        if not is_json_dict(raw):
            raise ValueError("Expected JSON object")
    except ValueError as exc:
        raise ProviderError(
            f"{provider_name} returned an invalid response payload."
        ) from exc

    text_parts: list[str] = []
    tool_calls: list[ToolCall] = []
    output = raw.get("output")
    for item in output if is_json_list(output) else ():
        if not is_json_dict(item):
            continue
        item_type = item.get("type")
        if item_type == "message":
            content = item.get("content")
            if is_json_list(content):
                text_parts.extend(
                    text
                    for part in content
                    if is_json_dict(part)
                    and part.get("type") == "output_text"
                    and isinstance(text := part.get("text"), str)
                )
        elif item_type == "function_call":
            tool_calls.append(
                ToolCall(
                    id=str(item.get("call_id") or item.get("id") or ""),
                    function=ToolFunction(
                        name=str(item.get("name") or ""),
                        arguments=str(item.get("arguments") or "{}"),
                    ),
                )
            )
    if not text_parts and not tool_calls:
        raise ProviderError(f"{provider_name} returned no response output.")
    return Message(
        role="assistant",
        content="".join(text_parts) or None,
        tool_calls=tool_calls,
        usage=parse_token_usage(
            raw.get("usage"), provider_name=provider_name, model_id=model
        ),
    )
