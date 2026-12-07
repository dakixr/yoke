"""Prompt-toolkit rendering helpers."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime
from threading import Lock, Thread

from yoke.agent.models import Message
from yoke.cli.image_input import format_attachment_lines
from yoke.cli.interactive.common import PendingPrompt, PromptCliState, session_busy
from yoke.cli.interactive.seeding import seed_session
from yoke.cli.interactive.toolbar import ToolbarState, format_bottom_toolbar
from yoke.cli.render import print_version_banner
from yoke.cli.render.base import Console


def initialize_prompt_toolkit_session(
    *,
    state: PromptCliState,
    replay_session: bool,
    replay_messages: list[Message] | None,
    replay_notice: str | None,
    scrollback_console: Console,
    start_turn: Callable[..., Thread],
) -> None:
    """Print the version banner and seed the session when needed."""
    print_version_banner(scrollback_console)
    seed_session(
        state,
        replay_session=replay_session,
        replay_messages=replay_messages,
        replay_notice=replay_notice,
        console=scrollback_console,
        start_turn=lambda prompt, message: start_turn(prompt, user_message=message),
    )


def _resolve_text(value: Callable[[], str | None] | str | None) -> str | None:
    if value is None or isinstance(value, str):
        return value
    return value()


def build_prompt_toolbar(
    *,
    state: PromptCliState,
    state_lock: Lock,
    provider_model_text: Callable[[], str | None] | str | None,
    spinner_frames: tuple[str, ...],
    root_label: str,
    session_title_text: Callable[[], str | None] | str | None = None,
) -> Callable[[], list[tuple[str, str]]]:
    """Create the toolbar callback used by prompt-toolkit."""

    def get_bottom_toolbar() -> list[tuple[str, str]]:
        with state_lock:
            toolbar = _snapshot_toolbar(
                state,
                spinner_frames=spinner_frames,
                provider_model=_resolve_text(provider_model_text),
                session_title=_resolve_text(session_title_text),
                root_label=root_label,
            )
        return format_bottom_toolbar(toolbar)

    return get_bottom_toolbar


def _snapshot_toolbar(
    state: PromptCliState,
    *,
    spinner_frames: tuple[str, ...],
    provider_model: str | None,
    session_title: str | None,
    root_label: str,
) -> ToolbarState:
    active = session_busy(state)
    view = state.view
    stop_pending = bool(
        state.active_stop_request and state.active_stop_request.is_set()
    )
    status = state.status_message
    if view is not None:
        stop_pending = view.runtime.state == "stopping"
        status = (
            f"Queue held: {view.held} · Ctrl+R to resume"
            if view.held
            else view.runtime.activity or ""
        )
        queued = [
            PendingPrompt(
                item.prompt,
                id=item.id,
                paused=item.phase == "paused",
                pause_cause=item.pause_cause,
                kind="steering" if item.delivery == "steer" else "queued",
            )
            for item in view.queue
        ]
    else:
        queued = list(state.pending_prompts)

    frame = None
    if active and not stop_pending:
        frame = spinner_frames[state.spinner_index % len(spinner_frames)]
        state.spinner_index += 1

    elapsed: float | None = None
    if state.turn_start_time is not None and active and not stop_pending:
        elapsed = time.monotonic() - state.turn_start_time
    if view is not None and view.runtime.started_at and active:
        elapsed = max(
            0.0,
            (
                datetime.now(UTC) - datetime.fromisoformat(view.runtime.started_at)
            ).total_seconds(),
        )

    return ToolbarState(
        worker_active=active,
        stop_pending=stop_pending,
        status_message=status,
        pending_prompts=queued,
        pending_images=format_attachment_lines(list(state.pending_images)),
        context_usage=state.context_usage_text,
        context_usage_percent=state.context_usage_percent,
        context_input_tokens=state.context_input_tokens,
        context_max_tokens=state.context_max_tokens,
        provider_model=provider_model,
        root_label=root_label,
        session_title=session_title,
        spinner_frame=frame,
        columns=_current_output_columns(),
        turn_elapsed_seconds=elapsed,
        turn_tool_count=state.turn_tool_count,
        turn_input_tokens=state.turn_input_tokens,
        turn_output_tokens=state.turn_output_tokens,
        turn_reasoning_tokens=state.turn_reasoning_tokens,
        turn_number=state.active_turn_id,
    )


def _current_output_columns() -> int | None:
    try:
        from prompt_toolkit.application.current import get_app_or_none
    except ImportError:
        return None
    app = get_app_or_none()
    return app.output.get_size().columns if app is not None else None
