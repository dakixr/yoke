"""Typed Responses event reduction and error classification for Codex transports."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import assert_never

from pydantic import BaseModel

from yoke._json import is_json_dict, is_mapping
from yoke.agent.models import Message, MessagePhase, ToolCall, ToolFunction
from yoke.ai.providers.base import (
    ProviderError,
    ProviderRateLimitError,
    ProviderServerError,
)
from yoke.ai.providers.usage import parse_token_usage

_TURN_STATE_HEADER = "x-codex-turn-state"

_TRANSIENT_MARKERS = (
    "server_error",
    "service_unavailable",
    "internal_error",
    "overloaded",
    "server_is_overloaded",
    "timeout",
    "bad_gateway",
    "gateway_timeout",
    "temporarily unavailable",
    "currently overloaded",
    "try again later",
)

_PREVIOUS_RESPONSE_MARKERS = (
    "previous_response_not_found",
    "codex_previous_response_stale",
    "previous_response_stale",
    "previous_response_id",
    "previous response anchor expired",
)


class CodexPreviousResponseNotFoundError(ProviderError):
    """The current account cannot access an earlier response anchor."""


@dataclass(frozen=True, slots=True)
class ResponseCreatedEvent:
    response_id: str


@dataclass(frozen=True, slots=True)
class ResponseErrorEvent:
    raw: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class OutputTextDeltaEvent:
    delta: str


@dataclass(frozen=True, slots=True)
class FunctionCallArgumentsDeltaEvent:
    item_id: str
    delta: str


@dataclass(frozen=True, slots=True)
class OutputItemDoneEvent:
    item: dict[str, object]


@dataclass(frozen=True, slots=True)
class ResponseCompletedEvent:
    response: dict[str, object]


@dataclass(frozen=True, slots=True)
class ResponseMetadataEvent:
    turn_state: str | None


@dataclass(frozen=True, slots=True)
class IgnoredEvent:
    pass


type CodexEvent = (
    ResponseCreatedEvent
    | ResponseErrorEvent
    | OutputTextDeltaEvent
    | FunctionCallArgumentsDeltaEvent
    | OutputItemDoneEvent
    | ResponseCompletedEvent
    | ResponseMetadataEvent
    | IgnoredEvent
)


@dataclass(frozen=True, slots=True)
class MessageOutputItem:
    role: str
    texts: tuple[str, ...]
    phase: MessagePhase | None


@dataclass(frozen=True, slots=True)
class FunctionCallOutputItem:
    item_id: str
    call_id: str
    name: str
    arguments: str | None


@dataclass(frozen=True, slots=True)
class OtherOutputItem:
    pass


type CodexOutputItem = MessageOutputItem | FunctionCallOutputItem | OtherOutputItem


class CodexResponseState(BaseModel):
    websocket: bool = True
    text_parts: list[str]
    snapshot_text_parts: list[str] = []
    function_calls: dict[str, dict[str, str]]
    completed_payload: dict[str, object] | None = None
    response_id: str | None = None
    usage_payload: object | None = None
    phase: MessagePhase | None = None
    output_items: list[dict[str, object]] = []


def parse_codex_event(event: Mapping[str, object]) -> CodexEvent:
    """Decode one raw Responses SSE/WebSocket dict into a typed event union."""
    event_type = event.get("type")
    if event_type in {"error", "response.failed"}:
        return ResponseErrorEvent(raw=event)
    if event_type == "response.created":
        response_id = _nested_response_id(event)
        return (
            ResponseCreatedEvent(response_id=response_id)
            if response_id
            else IgnoredEvent()
        )
    if event_type == "response.output_text.delta":
        delta = event.get("delta")
        return (
            OutputTextDeltaEvent(delta=delta)
            if isinstance(delta, str)
            else IgnoredEvent()
        )
    if event_type == "response.function_call_arguments.delta":
        item_id = str(event.get("item_id") or event.get("output_index") or "")
        return (
            FunctionCallArgumentsDeltaEvent(
                item_id=item_id, delta=str(event.get("delta") or "")
            )
            if item_id
            else IgnoredEvent()
        )
    if event_type == "response.output_item.done":
        item = event.get("item")
        return OutputItemDoneEvent(item=item) if is_json_dict(item) else IgnoredEvent()
    if event_type in {"response.completed", "response.done"}:
        response = event.get("response")
        return (
            ResponseCompletedEvent(response=response)
            if is_json_dict(response)
            else IgnoredEvent()
        )
    if event_type == "response.metadata":
        return ResponseMetadataEvent(turn_state=extract_turn_state(event))
    return IgnoredEvent()


def parse_output_item(
    item: Mapping[str, object], *, fallback_index: int = 0
) -> CodexOutputItem:
    """Decode one Responses output item dict into a typed union."""
    item_type = item.get("type")
    if item_type == "function_call":
        item_id = str(item.get("id") or item.get("call_id") or fallback_index)
        raw_args = item.get("arguments")
        return FunctionCallOutputItem(
            item_id=item_id,
            call_id=str(item.get("call_id") or item_id),
            name=str(item.get("name") or ""),
            arguments=str(raw_args) if raw_args else None,
        )
    if item_type == "message":
        raw_role = item.get("role")
        role = raw_role if isinstance(raw_role, str) and raw_role else "assistant"
        texts = tuple(_extract_output_texts(item.get("content")))
        return MessageOutputItem(
            role=role,
            texts=texts,
            phase=normalize_message_phase(item.get("phase")),
        )
    return OtherOutputItem()


def extract_turn_state(event: Mapping[str, object]) -> str | None:
    """Extract x-codex-turn-state from a response.metadata event if present."""
    if event.get("type") != "response.metadata":
        return None
    headers = event.get("headers")
    if not isinstance(headers, Mapping):
        return None
    for name, value in headers.items():
        if isinstance(name, str) and name.lower() == _TURN_STATE_HEADER:
            if isinstance(value, str) and value.strip():
                return value.strip()
            return None
    return None


def reduce_event(event: Mapping[str, object], state: CodexResponseState) -> None:
    """Apply one Responses SSE or WebSocket event to mutable response state."""
    if isinstance(usage := event.get("usage"), dict):
        state.usage_payload = usage
    parsed = parse_codex_event(event)
    match parsed:
        case ResponseCreatedEvent(response_id=response_id):
            state.response_id = response_id
        case ResponseErrorEvent(raw=raw):
            raise classify_error_event(raw, websocket=state.websocket)
        case OutputTextDeltaEvent(delta=delta):
            state.text_parts.append(delta)
        case FunctionCallArgumentsDeltaEvent(item_id=item_id, delta=delta):
            item = state.function_calls.setdefault(item_id, {})
            item["arguments"] = item.get("arguments", "") + delta
        case OutputItemDoneEvent(item=item):
            state.output_items.append(item)
            _reduce_output_item(
                parse_output_item(item, fallback_index=len(state.function_calls)),
                state,
            )
        case ResponseCompletedEvent(response=response):
            _apply_completed_response(response, state)
        case ResponseMetadataEvent() | IgnoredEvent():
            pass
        case _:
            assert_never(parsed)


def _apply_completed_response(
    response: dict[str, object], state: CodexResponseState
) -> None:
    state.completed_payload = response
    completed_output = response.get("output")
    if not state.output_items and isinstance(completed_output, list):
        state.output_items.extend(
            item for item in completed_output if is_json_dict(item)
        )
    response_id = response.get("id")
    if isinstance(response_id, str) and response_id:
        state.response_id = response_id
    state.usage_payload = response.get("usage") or state.usage_payload


def _reduce_output_item(item: CodexOutputItem, state: CodexResponseState) -> None:
    match item:
        case FunctionCallOutputItem(
            item_id=item_id, call_id=call_id, name=name, arguments=arguments
        ):
            _store_function_call(
                state.function_calls, item_id, call_id, name, arguments
            )
        case MessageOutputItem(texts=texts, phase=phase):
            if not state.websocket:
                return
            if phase == "final_answer" or (
                phase == "commentary" and state.phase is None
            ):
                state.phase = phase
            state.snapshot_text_parts.extend(texts)
        case OtherOutputItem():
            pass
        case _:
            assert_never(item)


def build_message(
    state: CodexResponseState,
    *,
    provider_name: str | None,
    model_id: str | None,
) -> Message:
    """Build the final assistant Message from accumulated stream state."""
    target_text = (
        state.text_parts
        if state.text_parts or not state.websocket
        else state.snapshot_text_parts
    )
    if state.completed_payload is not None:
        merge_completed_response(
            state.completed_payload, target_text, state.function_calls
        )
        state.usage_payload = (
            state.completed_payload.get("usage") or state.usage_payload
        )
    phase = (
        message_phase_from_completed_response(state.completed_payload) or state.phase
    )
    tool_calls = [
        ToolCall(
            id=item.get("call_id") or item_id,
            function=ToolFunction(
                name=item.get("name") or "",
                arguments=item.get("arguments") or "{}",
            ),
        )
        for item_id, item in state.function_calls.items()
        if item.get("name")
    ]
    return Message(
        role="assistant",
        content="".join(target_text) or None,
        tool_calls=tool_calls,
        phase=phase,
        usage=parse_token_usage(
            state.usage_payload,
            provider_name=provider_name,
            model_id=model_id,
        ),
    )


def classify_error_event(
    event: Mapping[str, object], *, websocket: bool = True
) -> ProviderError:
    """Map a Codex error or response.failed event to a typed ProviderError."""
    if not websocket:
        return _classify_sse_error(event)
    haystack, status_code = _extract_websocket_error_details(event)
    if "websocket_connection_limit_reached" in haystack:
        return ProviderServerError(
            f"Codex WebSocket connection limit reached: {event}", status_code=503
        )
    if _is_previous_response_problem(haystack):
        return CodexPreviousResponseNotFoundError(
            f"Codex WebSocket previous response was not found: {event}",
            status_code=status_code,
        )
    if "rate_limit" in haystack or status_code == 429:
        return ProviderRateLimitError(f"Codex WebSocket rate limited: {event}")
    if status_code in {500, 502, 503, 504} or _has_transient_marker(haystack):
        return ProviderServerError(
            f"Codex WebSocket stream failed: {event}", status_code=503
        )
    return ProviderError(
        f"Codex WebSocket stream failed: {event}", status_code=status_code
    )


def _classify_sse_error(event: Mapping[str, object]) -> ProviderError:
    payload = event.get("error")
    haystack = _error_haystack(payload) if is_mapping(payload) else ""
    if _has_transient_marker(haystack):
        return ProviderServerError(f"Codex stream failed: {event}", status_code=503)
    if "rate_limit" in haystack:
        return ProviderRateLimitError(f"Codex stream rate limited: {event}")
    return ProviderError(f"Codex stream failed: {event}")


def _extract_websocket_error_details(
    event: Mapping[str, object],
) -> tuple[str, int | None]:
    error_payload = event.get("error")
    response_payload = event.get("response")
    if not isinstance(error_payload, Mapping) and isinstance(response_payload, Mapping):
        nested = response_payload.get("error")
        if isinstance(nested, Mapping):
            error_payload = nested
    haystack = _error_haystack(error_payload) if is_mapping(error_payload) else ""
    raw_status = event.get("status") or event.get("status_code")
    if not raw_status and isinstance(response_payload, Mapping):
        raw_status = response_payload.get("status") or response_payload.get(
            "status_code"
        )
    status_code = (
        raw_status
        if isinstance(raw_status, int) and not isinstance(raw_status, bool)
        else None
    )
    return haystack, status_code


def _error_haystack(payload: Mapping[str, object]) -> str:
    return " ".join(
        str(payload.get(key) or "").lower() for key in ("type", "code", "message")
    )


def _has_transient_marker(haystack: str) -> bool:
    return any(marker in haystack for marker in _TRANSIENT_MARKERS)


def _is_previous_response_problem(haystack: str) -> bool:
    return (
        any(marker in haystack for marker in _PREVIOUS_RESPONSE_MARKERS)
        or ("previous" in haystack and "not found" in haystack)
        or ("prev" in haystack and "msg" in haystack)
    )


def merge_completed_response(
    payload: Mapping[str, object],
    text_parts: list[str],
    function_calls: dict[str, dict[str, str]],
) -> None:
    """Merge output items from a completed response payload into stream buffers."""
    output = payload.get("output")
    if not isinstance(output, list):
        return
    existing_text = "".join(text_parts)
    for index, raw_item in enumerate(output):
        if not is_mapping(raw_item):
            continue
        parsed = parse_output_item(raw_item, fallback_index=index)
        match parsed:
            case MessageOutputItem(texts=texts):
                text_parts.extend(text for text in texts if text not in existing_text)
            case FunctionCallOutputItem(
                item_id=item_id, call_id=call_id, name=name, arguments=arguments
            ):
                _store_function_call(function_calls, item_id, call_id, name, arguments)
            case OtherOutputItem():
                pass
            case _:
                assert_never(parsed)


def message_phase_from_completed_response(
    payload: Mapping[str, object] | None,
) -> MessagePhase | None:
    """Extract the highest-precedence message phase from a completed response."""
    if payload is None:
        return None
    output = payload.get("output")
    if not isinstance(output, list):
        return None
    seen_commentary = False
    for raw_item in output:
        if not is_mapping(raw_item):
            continue
        parsed = parse_output_item(raw_item)
        if isinstance(parsed, MessageOutputItem):
            if parsed.phase == "final_answer":
                return "final_answer"
            if parsed.phase == "commentary":
                seen_commentary = True
    return "commentary" if seen_commentary else None


def normalize_message_phase(value: object) -> MessagePhase | None:
    """Normalize raw Codex message phase values."""
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower().replace("-", "_")
    if normalized in {"commentary", "preamble"}:
        return "commentary"
    if normalized in {"final_answer", "final"}:
        return "final_answer"
    return None


def _store_function_call(
    function_calls: dict[str, dict[str, str]],
    item_id: str,
    call_id: str,
    name: str,
    arguments: str | None,
) -> None:
    stored = function_calls.setdefault(item_id, {})
    stored["call_id"] = call_id
    stored["name"] = name
    stored["arguments"] = arguments or stored.get("arguments") or "{}"


def _nested_response_id(event: Mapping[str, object]) -> str | None:
    response = event.get("response")
    if not isinstance(response, Mapping):
        return None
    response_id = response.get("id")
    return response_id if isinstance(response_id, str) and response_id else None


def _extract_output_texts(content_items: object) -> list[str]:
    if not isinstance(content_items, list):
        return []
    return [
        text
        for part in content_items
        if isinstance(part, Mapping)
        and part.get("type") in {"output_text", "text"}
        and isinstance(text := part.get("text"), str)
    ]
