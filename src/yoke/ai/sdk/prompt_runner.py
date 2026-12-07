"""Execution implementation for the public SDK Agent facade."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path

from yoke.agent.context.helpers import append_control_message
from yoke.agent.internal_events import INTERNAL_EVENT_METADATA_KEY
from yoke.agent.loop.agent import RuntimeAgent
from yoke.agent.loop.types import (
    AfterToolCallHook,
    AgentEventHandler,
    BeforeToolCallHook,
    StopRequested,
)
from yoke.agent.models import AgentContext, Message
from yoke.agent_runs.reporting import Reporter
from yoke.ai.providers.usage_context import usage_metric_context
from yoke.ai.sdk.messages import build_prompt_message, to_agent_result
from yoke.ai.sdk.observability import (
    AgentObserver,
    compose_event_handler,
    notify_observers,
)
from yoke.ai.sdk.structured import structured_output_retry_message
from yoke.ai.sdk.types import AgentResult, Image, StructuredOutputError

STRUCTURED_OUTPUT_MAX_ATTEMPTS = 3


@dataclass(frozen=True, slots=True)
class PromptRequest[StructuredT]:
    """Normalized parameters for one SDK Agent.prompt() invocation."""

    prompt: str
    images: Sequence[Image | str | Path] = ()
    image_urls: Sequence[str] = ()
    output_type: type[StructuredT] | None = None
    on_event: AgentEventHandler | None = None
    observer: AgentObserver | None = None
    stop_requested: StopRequested | None = None
    before_tool_call: BeforeToolCallHook | None = None
    after_tool_call: AfterToolCallHook | None = None


@dataclass(frozen=True, slots=True)
class PromptHost:
    """Explicit capabilities provided by Agent to execute a prompt cleanly."""

    runtime: RuntimeAgent
    observer: AgentObserver | None
    autosave: bool
    save_final: Callable[[], None]
    save_checkpoint: Callable[[AgentContext], None]
    track: Callable[[], AbstractContextManager[Reporter | None]]


def run_agent_prompt[StructuredT](
    host: PromptHost,
    request: PromptRequest[StructuredT],
) -> AgentResult[StructuredT]:
    """Run one prompt while the caller owns the agent prompt lock."""
    with host.track() as reporter:
        on_event = _with_tracking(request.on_event, reporter)
        result = _run_observed_prompt(host, request, on_event=on_event)
        if reporter is not None:
            reporter.finish(
                "completed" if result.status == "completed" else "cancelled"
            )
        return result


def _with_tracking(
    on_event: AgentEventHandler | None, reporter: Reporter | None
) -> AgentEventHandler | None:
    if reporter is None:
        return on_event

    def tracked_event(name: str, payload: dict[str, object]) -> None:
        if name == "tool_execution_start":
            reporter.tool(payload.get("tool_name"))
        if on_event is not None:
            on_event(name, payload)

    return tracked_event


def _run_observed_prompt[StructuredT](
    host: PromptHost,
    request: PromptRequest[StructuredT],
    *,
    on_event: AgentEventHandler | None,
) -> AgentResult[StructuredT]:
    observers = tuple(
        item for item in (host.observer, request.observer) if item is not None
    )
    event_handler = compose_event_handler(on_event, observers)
    notify_observers(observers, "agent_start", {"prompt": request.prompt})
    try:
        result = _run_attempts(host, request, on_event=event_handler)
        if host.autosave:
            host.save_final()
    except BaseException as exc:
        notify_observers(
            observers,
            "agent_error",
            {"error": str(exc), "error_type": type(exc).__name__},
        )
        raise
    notify_observers(
        observers,
        "agent_end",
        {
            "output": result.output,
            "status": result.status,
            "iterations": result.iterations,
        },
    )
    return result


def _run_attempts[StructuredT](
    host: PromptHost,
    request: PromptRequest[StructuredT],
    *,
    on_event: AgentEventHandler | None,
) -> AgentResult[StructuredT]:
    user_message = build_prompt_message(
        request.prompt,
        images=request.images,
        image_urls=request.image_urls,
        output_type=request.output_type,
    )
    attempts = 1 if request.output_type is None else STRUCTURED_OUTPUT_MAX_ATTEMPTS
    last_error: StructuredOutputError | None = None
    retry_instructions: list[Message] = []

    try:
        for attempt in range(attempts):
            retry_scope = (
                usage_metric_context(call_kind="structured_output_retry")
                if attempt > 0
                else nullcontext()
            )
            with retry_scope:
                runtime_result = host.runtime.run(
                    request.prompt if attempt == 0 else "",
                    user_message=user_message if attempt == 0 else None,
                    append_user_message=attempt == 0,
                    on_event=on_event,
                    stop_requested=request.stop_requested,
                    before_tool_call=request.before_tool_call,
                    after_tool_call=request.after_tool_call,
                    after_tool_result_appended=(
                        host.save_checkpoint if host.autosave else None
                    ),
                )
            try:
                return to_agent_result(runtime_result, output_type=request.output_type)
            except StructuredOutputError as exc:
                last_error = exc
                if request.output_type is not None and attempt < attempts - 1:
                    _append_structured_retry(
                        host.runtime, request.output_type, exc, retry_instructions
                    )
    finally:
        _strip_retry_instructions(host.runtime, retry_instructions)

    if last_error is not None:
        raise last_error
    raise RuntimeError("Agent did not return a result.")


def _live_context(runtime: RuntimeAgent) -> AgentContext | None:
    if not runtime.has_state:
        return None
    return runtime.context_for_messages(runtime.messages)


def _append_structured_retry(
    runtime: RuntimeAgent,
    output_type: type[object],
    exc: StructuredOutputError,
    retry_instructions: list[Message],
) -> None:
    context = _live_context(runtime)
    if context is None:
        return
    retry_message = structured_output_retry_message(output_type, exc)
    context.instructions.append(retry_message)
    retry_instructions.append(retry_message)
    append_control_message(
        context,
        Message.user("Retry with corrected structured output."),
        metadata={INTERNAL_EVENT_METADATA_KEY: "structured_output_retry"},
    )


def _strip_retry_instructions(
    runtime: RuntimeAgent, retry_instructions: list[Message]
) -> None:
    if not retry_instructions:
        return
    context = _live_context(runtime)
    if context is None:
        return
    retry_ids = {id(item) for item in retry_instructions}
    context.instructions[:] = [
        item
        for item in context.instructions
        if id(item) not in retry_ids and item not in retry_instructions
    ]
