"""Prompt-toolkit turn execution helpers."""

from __future__ import annotations

import time
from collections.abc import Callable
from threading import Lock
from typing import Literal

from yoke.agent.models import Message
from yoke.cli.backend.daemon import DaemonActiveSession, DaemonSessionBackend
from yoke.cli.backend.values import EventRenderer
from yoke.cli.interactive.common import (
    Idle,
    PromptCliState,
    Stopping,
    TurnFailure,
    TurnStopped,
    TurnSuccess,
)
from yoke.cli.interactive.prompt.scrollback import ScrollbackSink
from yoke.cli.interactive.queue.snapshot import queue_reload
from yoke.cli.interactive.renderer import PromptToolkitLiveRenderer
from yoke.cli.interactive.turn_stream import render_turn_events


def run_prompt_turn(
    *,
    turn_id: int,
    prompt: str,
    agent: DaemonSessionBackend,
    user_message: Message | None,
    handle_outcome: Callable[[int, TurnSuccess | TurnFailure | TurnStopped], None],
    turn_renderer_factory: Callable[[int], EventRenderer],
    delivery: Literal["queue", "steer"] = "queue",
    on_submitted: Callable[[str], None] = lambda _: None,
    on_finished: Callable[[str], None] = lambda _: None,
) -> None:
    """Execute one prompt-toolkit turn in a worker thread."""
    submitted = agent.submit(prompt, user_message=user_message, delivery=delivery)
    on_submitted(submitted.input_id)
    try:
        render_turn_events(submitted, turn_renderer_factory(turn_id))
        handle_outcome(turn_id, submitted.result())
    finally:
        on_finished(submitted.input_id)


def handle_prompt_turn_outcome(
    *,
    turn_id: int,
    outcome: TurnSuccess | TurnFailure | TurnStopped,
    state: PromptCliState,
    state_lock: Lock,
    renderer: PromptToolkitLiveRenderer,
    scrollback: ScrollbackSink,
) -> bool | None:
    """Apply a completed turn outcome to prompt-toolkit session state."""
    with state_lock:
        input_id = state.rendering_inputs.get(turn_id)
        fenced = (
            input_id in state.fenced_inputs
            if input_id
            else turn_id in state.abandoned_turn_ids
        )
        if fenced or (state.view is None and turn_id != state.active_turn_id):
            state.abandoned_turn_ids.discard(turn_id)
            state.steered_turn_ids.discard(turn_id)
            return None
        was_steered = turn_id in state.steered_turn_ids
        state.steered_turn_ids.discard(turn_id)
        # Claim completion under the cancellation lock so a late stop cannot
        # mix stopped UI with an already-accepted outcome.
        state.phase = Stopping(turn_id=turn_id, worker=state.worker)
        summary_args = (
            state.turn_start_time,
            state.turn_tool_count,
            state.turn_input_tokens,
            state.turn_output_tokens,
        )
    match outcome:
        case TurnFailure(error=error, messages=messages):
            if messages is not None:
                with state_lock:
                    state.messages = messages
            renderer.print_error(str(error))
        case TurnStopped(result=result, messages=messages):
            stopped_messages = result.messages if result is not None else messages
            if stopped_messages is not None:
                with state_lock:
                    state.messages = stopped_messages
            scrollback.emit(
                "notice",
                "Model steered."
                if was_steered
                else "Stopped current turn. Send a correction to continue from here.",
            )
        case TurnSuccess(result=result):
            with state_lock:
                state.messages = result.messages
            renderer.print_agent_output(result.output)
            emit_turn_summary(renderer, *summary_args)
            scrollback.emit("bell")
            return was_steered
    emit_turn_summary(renderer, *summary_args)
    return was_steered


def finish_prompt_turn(
    *,
    state: PromptCliState,
    state_lock: Lock,
    active_session: DaemonActiveSession,
    request_context_usage: Callable[[str], None],
) -> bool:
    """Clear active turn phase, sync daemon queue, and return shutdown flag."""
    with state_lock:
        state.phase = Idle()
        should_finish = state.shutdown_requested
    if not should_finish:
        with state.queue_lock:
            queue_reload(state, active_session)
    request_context_usage("")
    return should_finish


def emit_turn_summary(
    renderer: PromptToolkitLiveRenderer,
    turn_start: float | None,
    tool_count: int,
    input_tokens: int | None,
    output_tokens: int | None,
    *,
    always: bool = False,
) -> None:
    """Emit the standard dim turn summary line."""
    if turn_start is None:
        return
    duration = time.monotonic() - turn_start
    if duration < 60 and not always:
        return
    renderer.emit_turn_summary(
        {
            "duration_seconds": duration,
            "tool_count": tool_count,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }
    )
