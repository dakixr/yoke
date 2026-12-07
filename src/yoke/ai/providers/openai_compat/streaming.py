"""Shared typed SSE parser for OpenAI Chat Completions streaming transports."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Annotated

import httpx
from pydantic import BaseModel, BeforeValidator, Field, StrictInt, StrictStr

from yoke._json import is_json_dict, is_json_list
from yoke.agent.models import Message, ToolCall, ToolFunction
from yoke.ai.providers.base import ProviderCancelledError, ProviderError
from yoke.ai.providers.usage import parse_token_usage


class _FunctionDelta(BaseModel):
    name: StrictStr | None = None
    arguments: StrictStr | None = None


def _empty_as_none(value: object) -> object:
    # Go treats empty optional tool fields as absent, including gateway sentinels.
    return value or None


class _ToolCallDelta(BaseModel):
    index: StrictInt | None = Field(default=None, ge=0)
    id: Annotated[StrictStr | None, BeforeValidator(_empty_as_none)] = None
    type: object = None
    function: Annotated[_FunctionDelta | None, BeforeValidator(_empty_as_none)] = None


class _ChoiceDelta(BaseModel):
    content: StrictStr | None = None
    reasoning_content: StrictStr | None = None
    tool_calls: Annotated[
        list[_ToolCallDelta] | None, BeforeValidator(_empty_as_none)
    ] = None


class _Choice(BaseModel):
    delta: _ChoiceDelta = Field(default_factory=_ChoiceDelta)
    finish_reason: object = None


def _lenient_choices(choices: object) -> list[_Choice]:
    # Z.AI uses the first choice and ignores malformed fields independently.
    if (
        not is_json_list(choices)
        or not choices
        or not is_json_dict(choice := choices[0])
    ):
        return []
    delta = choice.get("delta")
    if not is_json_dict(delta):
        return []
    calls = delta.get("tool_calls")
    return [
        _Choice(
            delta=_ChoiceDelta(
                content=_text_field(delta, "content"),
                reasoning_content=_text_field(delta, "reasoning_content"),
                tool_calls=[
                    _lenient_tool_call(call) for call in calls if is_json_dict(call)
                ]
                if is_json_list(calls)
                else None,
            )
        )
    ]


def _lenient_tool_call(call: dict[str, object]) -> _ToolCallDelta:
    index = call.get("index")
    function = call.get("function")
    return _ToolCallDelta.model_construct(
        index=index if isinstance(index, int) else 0,
        id=_text_field(call, "id"),
        type=_text_field(call, "type"),
        function=_FunctionDelta(
            name=_text_field(function, "name"),
            arguments=_text_field(function, "arguments"),
        )
        if is_json_dict(function)
        else None,
    )


def _text_field(payload: dict[str, object], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) else None


@dataclass(frozen=True, slots=True)
class ChatSSEOptions:
    """Provider-specific validation policy for a Chat Completions SSE stream."""

    provider_name: str
    model_id: str
    label: str
    strict: bool = True
    reject_empty: bool = False


@dataclass(slots=True)
class _ToolCallBuffer:
    call_id: str = ""
    call_type: str = "function"
    name: str = ""
    arguments: str = ""

    def merge(self, delta: _ToolCallDelta, *, use_wire_type: bool) -> None:
        if delta.id:
            self.call_id = delta.id
        if use_wire_type and isinstance(delta.type, str) and delta.type:
            self.call_type = delta.type
        if delta.function is not None:
            if delta.function.name:
                self.name += delta.function.name
            if delta.function.arguments:
                self.arguments += delta.function.arguments

    def to_tool_call(self) -> ToolCall:
        return ToolCall(
            id=self.call_id,
            type=self.call_type,
            function=ToolFunction(name=self.name, arguments=self.arguments),
        )


@dataclass(slots=True)
class _StreamAccumulator:
    options: ChatSSEOptions
    content: list[str] = field(default_factory=list)
    reasoning: list[str] = field(default_factory=list)
    tool_calls: dict[int, _ToolCallBuffer] = field(default_factory=dict)
    usage: dict[str, object] | None = None
    finished: bool = False
    done: bool = False

    def consume_raw(self, raw: str) -> None:
        if raw.strip() == "[DONE]":
            self.done = True
            return
        try:
            payload = json.loads(raw)
            if self.options.strict and (
                not is_json_dict(payload) or payload.get("error")
            ):
                raise ProviderError(f"{self.options.label} returned a stream error.")
            if is_json_dict(payload):
                self._consume_payload(payload)
        except ValueError as exc:
            if self.options.strict:
                raise ProviderError(
                    f"{self.options.label} returned an invalid stream payload."
                ) from exc

    def _consume_payload(self, payload: dict[str, object]) -> None:
        usage = payload.get("usage")
        if is_json_dict(usage):
            self.usage = usage
        choices = payload.get("choices", [])
        if not self.options.strict:
            for choice in _lenient_choices(choices):
                self._apply_choice(choice)
            return
        if not is_json_list(choices):
            if choices in ({}, ""):
                return
            raise ValueError("Expected a list of stream choices")
        for choice in choices:
            if not is_json_dict(choice):
                raise ValueError("Expected a stream choice object")
            if choice.get("index", 0) == 0:
                self._apply_choice(_Choice.model_validate(choice))

    def _apply_choice(self, choice: _Choice) -> None:
        delta = choice.delta
        if delta.content:
            self.content.append(delta.content)
        if delta.reasoning_content:
            self.reasoning.append(delta.reasoning_content)
        for part in delta.tool_calls or ():
            index = self._resolve_tool_index(part)
            self.tool_calls.setdefault(index, _ToolCallBuffer()).merge(
                part, use_wire_type=not self.options.strict
            )
        if choice.finish_reason is not None:
            self.finished = True

    def _resolve_tool_index(self, part: _ToolCallDelta) -> int:
        if part.index is not None:
            return part.index
        if self.options.strict:
            raise ProviderError(
                f"{self.options.label} returned an invalid stream payload."
            )
        return 0

    def finalize(self) -> Message:
        if self.options.strict and (not self.done or not self.finished):
            raise ProviderError(f"{self.options.label} stream ended before completion.")
        assembled_calls = self._finalize_tool_calls()
        content = "".join(self.content) or None
        reasoning = "".join(self.reasoning) or None
        if (
            self.options.reject_empty
            and not content
            and not assembled_calls
            and not reasoning
        ):
            raise ProviderError(
                f"{self.options.label} returned an empty streaming completion."
            )
        message = Message(
            role="assistant",
            content=content,
            reasoning_content=reasoning,
            tool_calls=assembled_calls,
        )
        if self.usage is not None:
            message.usage = parse_token_usage(
                self.usage,
                provider_name=self.options.provider_name,
                model_id=self.options.model_id,
            )
        return message

    def _finalize_tool_calls(self) -> list[ToolCall]:
        ordered = [self.tool_calls[idx] for idx in sorted(self.tool_calls)]
        if self.options.strict and any(
            not call.call_id or not call.name for call in ordered
        ):
            raise ProviderError(
                f"{self.options.label} returned an invalid stream payload."
            )
        return [call.to_tool_call() for call in ordered if call.call_id and call.name]


def parse_chat_sse_response(
    response: httpx.Response,
    *,
    options: ChatSSEOptions,
    cancel_requested: Callable[[], bool],
) -> Message:
    """Read a Chat Completions SSE response into one normalized assistant Message."""
    acc = _StreamAccumulator(options=options)
    for event_data in _iter_sse_data(
        response, cancel_requested=cancel_requested, multiline=options.strict
    ):
        acc.consume_raw(event_data)
        if acc.done:
            break
    return acc.finalize()


def _iter_sse_data(
    response: httpx.Response,
    *,
    cancel_requested: Callable[[], bool],
    multiline: bool,
) -> Iterator[str]:
    buffer: list[str] = []
    for line in response.iter_lines():
        if cancel_requested():
            raise ProviderCancelledError()
        if line.startswith("data:"):
            data = line[5:].lstrip()
            if multiline:
                buffer.append(data)
            else:
                yield data
        elif multiline and not line and buffer:
            yield "\n".join(buffer)
            buffer.clear()
    if buffer:
        yield "\n".join(buffer)
