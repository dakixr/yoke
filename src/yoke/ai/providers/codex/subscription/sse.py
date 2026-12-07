"""Parse Codex SSE text, tools, image results and routing metadata."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping

import httpx

from yoke._json import is_json_list
from yoke.agent.models import Message
from yoke.ai.providers.base import ProviderCancelledError, ProviderError
from yoke.ai.providers.cancellation import cancellation_watcher
from yoke.ai.providers.codex.events import (
    CodexResponseState,
    build_message,
    extract_turn_state,
    reduce_event,
)


def consume_sse_response(
    response: httpx.Response,
    *,
    provider_name: str | None = None,
    model_id: str | None = None,
    cancel_requested: Callable[[], bool] | None = None,
    turn_state_updated: Callable[[str], None] | None = None,
) -> Message:
    """Read a Codex Responses SSE stream into one normalized Message."""
    state = CodexResponseState(text_parts=[], function_calls={}, websocket=False)
    with cancellation_watcher(cancel_requested, response.close):
        try:
            for event in _iter_sse_json_events(
                response, cancel_requested=cancel_requested
            ):
                capture_turn_state(event, turn_state_updated)
                reduce_event(event, state)
        except httpx.HTTPError as exc:
            if cancel_requested is not None and cancel_requested():
                raise ProviderCancelledError() from exc
            raise
    return build_message(state, provider_name=provider_name, model_id=model_id)


def consume_hosted_image_sse_response(response: httpx.Response) -> str:
    """Read a hosted image generation SSE stream and return the final base64 PNG."""
    latest_image: str | None = None
    for event in _iter_sse_json_events(response, cancel_requested=None):
        latest_image = _extract_hosted_image(event) or latest_image
    if not latest_image:
        raise ProviderError("Codex image generation did not return image data.")
    return latest_image


def handle_hosted_image_sse_event(
    lines: list[str], latest_image: str | None
) -> str | None:
    """Parse one raw SSE block from hosted image generation."""
    event = _parse_sse_block(lines)
    if event is None:
        return latest_image
    return _extract_hosted_image(event) or latest_image


def capture_turn_state(
    event: Mapping[str, object], callback: Callable[[str], None] | None
) -> None:
    """Forward x-codex-turn-state metadata headers to the active provider."""
    if callback is None:
        return
    turn_state = extract_turn_state(event)
    if turn_state is not None:
        callback(turn_state)


def _iter_sse_json_events(
    response: httpx.Response,
    *,
    cancel_requested: Callable[[], bool] | None,
) -> Iterator[dict[str, object]]:
    event_lines: list[str] = []
    for line in response.iter_lines():
        if cancel_requested is not None and cancel_requested():
            raise ProviderCancelledError()
        if line == "":
            if (event := _parse_sse_block(event_lines)) is not None:
                yield event
            event_lines = []
        else:
            event_lines.append(line)
    if event_lines and (event := _parse_sse_block(event_lines)) is not None:
        yield event


def _parse_sse_block(lines: list[str]) -> dict[str, object] | None:
    raw = "\n".join(line[5:].strip() for line in lines if line.startswith("data:"))
    if not raw or raw == "[DONE]":
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_hosted_image(event: Mapping[str, object]) -> str | None:
    event_type = event.get("type")
    if event_type in {"error", "response.failed"}:
        raise ProviderError(f"Codex image generation failed: {event}")
    if event_type == "response.image_generation_call.partial_image":
        partial = event.get("partial_image_b64")
        return partial if isinstance(partial, str) and partial else None
    if event_type == "response.output_item.done":
        return _image_result_from_item(event.get("item"))
    if event_type in {"response.completed", "response.done"}:
        response_payload = event.get("response")
        if isinstance(response_payload, Mapping):
            for item in _as_list(response_payload.get("output")):
                if (result := _image_result_from_item(item)) is not None:
                    return result
    return None


def _image_result_from_item(item: object) -> str | None:
    if not isinstance(item, Mapping) or item.get("type") != "image_generation_call":
        return None
    result = item.get("result")
    return result if isinstance(result, str) and result else None


def _as_list(value: object) -> list[object]:
    return value if is_json_list(value) else []
