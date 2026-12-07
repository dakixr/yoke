"""Prompt-toolkit prompt submission and slash-command dispatch."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from threading import Lock, Thread

from yoke.agent.models import Message
from yoke.cli.backend.daemon import DaemonActiveSession, DaemonSessionBackend
from yoke.cli.backend.daemon.queue import load_prompt_queue_state
from yoke.cli.backend.values import ActiveSessionRef
from yoke.cli.interactive.command_host import CommandCallbacks
from yoke.cli.interactive.commands import find_command, handle_slash_command
from yoke.cli.interactive.common import PendingPrompt, PromptCliState, session_busy
from yoke.cli.interactive.prompt.submission import submit_prompt_toolkit_prompt
from yoke.cli.interactive.queue.mutations import (
    QUEUE_MANAGER_CONFLICT_NOTICE,
    attach_pending_image,
    replace_prompt_queue,
)
from yoke.cli.interactive.queue.snapshot import queue_reload
from yoke.cli.interactive.skill_commands import is_skill_command
from yoke.cli.render import print_scrollback_notice, print_session_scrollback
from yoke.cli.render.base import Console


def update_status_context_usage(
    payload: dict[str, object],
    *,
    state: PromptCliState,
    state_lock: Lock,
    invalidate_prompt: Callable[[], None],
    format_context_usage_text: Callable[[Mapping[str, object] | None], str | None],
) -> None:
    """Update prompt-toolkit context usage immediately from an event payload."""
    with state_lock:
        state.context_usage_text = format_context_usage_text(payload)
    invalidate_prompt()


def persist_prompt_exit_state(
    *,
    state: PromptCliState,
    state_lock: Lock,
    agent: DaemonSessionBackend,
) -> None:
    """Persist prompt-toolkit state before leaving the interactive loop."""
    with state_lock:
        thinking_effort = state.thinking_effort
    agent.persist_metadata(thinking_effort)


@dataclass(frozen=True, slots=True)
class PromptSubmissionContext:
    """Long-lived prompt application dependencies that submissions use."""

    state: PromptCliState
    agent: DaemonSessionBackend
    active_session_ref: ActiveSessionRef
    scrollback_console: Console
    state_lock: Lock
    invalidate_prompt: Callable[[], None]
    request_exit: Callable[[], None]
    start_turn: Callable[..., Thread]
    steer_active_turn: Callable[..., bool]
    format_context_usage_text: Callable[[Mapping[str, object] | None], str | None]
    start_compaction: Callable[[], Thread] | None = None
    open_process_inspector: Callable[[], None] | None = None
    request_context_usage: Callable[[str], None] | None = None
    on_editor_text: Callable[[str], None] | None = None


def process_prompt_toolkit_prompt(  # noqa: PLR0913 - keyword API that the prompt app and many prompt-loop tests call directly
    prompt: str,
    *,
    state: PromptCliState,
    agent: DaemonSessionBackend,
    active_session_ref: ActiveSessionRef,
    scrollback_console: Console,
    state_lock: Lock,
    invalidate_prompt: Callable[[], None],
    request_exit: Callable[[], None],
    start_turn: Callable[..., Thread],
    steer_active_turn: Callable[..., bool],
    format_context_usage_text: Callable[[Mapping[str, object] | None], str | None],
    update_status: Callable[[str], None] | None = None,
    start_compaction: Callable[[], Thread] | None = None,
    open_process_inspector: Callable[[], None] | None = None,
    request_context_usage: Callable[[str], None] | None = None,
    on_editor_text: Callable[[str], None] | None = None,
    submit_action: str | None = None,
) -> DaemonActiveSession:
    """Process one submitted prompt-toolkit prompt."""
    del update_status
    return _process_prompt(
        prompt,
        PromptSubmissionContext(
            state=state,
            agent=agent,
            active_session_ref=active_session_ref,
            scrollback_console=scrollback_console,
            state_lock=state_lock,
            invalidate_prompt=invalidate_prompt,
            request_exit=request_exit,
            start_turn=start_turn,
            steer_active_turn=steer_active_turn,
            format_context_usage_text=format_context_usage_text,
            start_compaction=start_compaction,
            open_process_inspector=open_process_inspector,
            request_context_usage=request_context_usage,
            on_editor_text=on_editor_text,
        ),
        submit_action=submit_action,
    )


def _process_prompt(
    prompt: str,
    context: PromptSubmissionContext,
    *,
    submit_action: str | None,
) -> DaemonActiveSession:
    state = context.state
    state_lock = context.state_lock
    active_session = context.active_session_ref.value
    with state_lock:
        action = state.submit_action if submit_action is None else submit_action
        if submit_action is None:
            state.submit_action = "steer"
    if not prompt and not state.pending_images:
        return active_session

    def submit_text(text: str) -> None:
        submit_prompt_toolkit_prompt(
            text,
            action=action,
            state=state,
            active_session=active_session,
            state_lock=state_lock,
            invalidate_prompt=context.invalidate_prompt,
            start_turn=context.start_turn,
            steer_active_turn=context.steer_active_turn,
        )

    if _consume_without_dispatch(
        prompt, action=action, context=context, submit_text=submit_text
    ):
        return active_session
    if prompt.strip().lower() == "/queue":
        result = _handle_queue_command(prompt, context)
        if result is not None:
            return result
    return _dispatch_slash_command(
        prompt,
        context=context,
        active_session=active_session,
        submit_text=submit_text,
    )


def _consume_without_dispatch(
    prompt: str,
    *,
    action: str,
    context: PromptSubmissionContext,
    submit_text: Callable[[str], None],
) -> bool:
    """Handle prompts that must not reach command dispatch right now."""
    state = context.state
    item = find_command(prompt)
    if item is not None and item.changes_session:
        with context.state_lock:
            active_work = session_busy(state)
        if active_work:
            print_scrollback_notice(
                context.scrollback_console,
                "Finish or stop the active turn before using /new or /fork.",
            )
            return True
    if action == "queue" and is_skill_command(prompt):
        with context.state_lock:
            must_wait = session_busy(state) or bool(
                state.view.queue if state.view else state.pending_prompts
            )
        if must_wait:
            submit_text(prompt)
            return True
    if prompt.lower() in {"exit", "quit"}:
        context.request_exit()
        return True
    return False


def _dispatch_slash_command(
    prompt: str,
    *,
    context: PromptSubmissionContext,
    active_session: DaemonActiveSession,
    submit_text: Callable[[str], None],
) -> DaemonActiveSession:
    """Run a slash command, or submit the prompt when it is not one."""
    state = context.state
    state_lock = context.state_lock
    command_deferred = False

    def try_start_compaction() -> bool:
        nonlocal command_deferred
        with state_lock:
            idle = not session_busy(state)
        if not idle or context.start_compaction is None:
            return False
        command_deferred = True
        context.start_compaction()
        if context.request_context_usage is not None:
            context.request_context_usage("")
        context.invalidate_prompt()
        return True

    replay_messages: list[Message] | None = None

    def capture_replay(messages: list[Message]) -> None:
        nonlocal replay_messages
        replay_messages = list(messages)

    handled, updated_messages, updated_session = handle_slash_command(
        prompt,
        agent=context.agent,
        active_session=active_session,
        messages=state.messages,
        console=context.scrollback_console,
        pending_images=state.pending_images,
        host=CommandCallbacks(
            start_compaction=try_start_compaction,
            on_context_usage=lambda payload: update_status_context_usage(
                payload,
                state=state,
                state_lock=state_lock,
                invalidate_prompt=context.invalidate_prompt,
                format_context_usage_text=context.format_context_usage_text,
            ),
            on_editor_text=context.on_editor_text,
            on_submit_prompt=submit_text,
            on_image_attached=lambda attachment: attach_pending_image(
                state=state,
                state_lock=state_lock,
                active_session=active_session,
                attachment=attachment,
            ),
            on_replay_messages=capture_replay,
            on_process_inspector=context.open_process_inspector,
            supports_tree=True,
        ),
    )
    if command_deferred:
        return context.active_session_ref.value
    if handled:
        return _apply_handled_command(
            context,
            active_session=active_session,
            updated_messages=updated_messages,
            updated_session=updated_session,
            replay_messages=replay_messages,
        )
    submit_text(prompt)
    return context.active_session_ref.value


def _handle_queue_command(
    prompt: str, context: PromptSubmissionContext
) -> DaemonActiveSession | None:
    state = context.state
    state_lock = context.state_lock
    active_session_ref = context.active_session_ref
    active_session = active_session_ref.value
    with state.queue_lock:
        queue_reload(state, active_session)
    with state_lock:
        manager_prompts = [p.copy_for_queue() for p in state.pending_prompts]
        manager_revision = state.queue_revision
    conflicted = False

    def save_queue(updated: list[PendingPrompt]) -> str | None:
        nonlocal conflicted
        saved = replace_prompt_queue(
            state=state,
            state_lock=state_lock,
            active_session=active_session,
            prompts=updated,
            expected_revision=manager_revision,
        )
        conflicted = not saved
        return None if saved else QUEUE_MANAGER_CONFLICT_NOTICE

    handled, updated_messages, updated_session = handle_slash_command(
        prompt,
        agent=context.agent,
        active_session=active_session,
        messages=state.messages,
        console=context.scrollback_console,
        pending_images=state.pending_images,
        pending_prompts=manager_prompts,
        host=CommandCallbacks(on_queue_replace=save_queue),
    )
    if not handled:
        return None
    with state_lock:
        state.messages = updated_messages
        active_session_ref.value = updated_session
    context.invalidate_prompt()
    if not conflicted:
        with state.queue_lock:
            queue_reload(state, updated_session)
    return updated_session


def _apply_handled_command(
    context: PromptSubmissionContext,
    *,
    active_session: DaemonActiveSession,
    updated_messages: list[Message],
    updated_session: DaemonActiveSession,
    replay_messages: list[Message] | None,
) -> DaemonActiveSession:
    state = context.state
    provider_effort, _levels = context.agent.thinking()
    switched_queue = (
        load_prompt_queue_state(updated_session)
        if updated_session.id != active_session.id
        else None
    )
    with context.state_lock:
        state.messages = updated_messages
        context.active_session_ref.value = updated_session
        if switched_queue is not None:
            state.pending_prompts = switched_queue.prompts
            state.pending_images = switched_queue.pending_images
            state.queue_revision = switched_queue.revision
            state.queue_session_id = updated_session.id
        state.thinking_effort = (
            provider_effort
            if isinstance(provider_effort, str) and provider_effort.strip()
            else None
        )
        editor_text = state.next_editor_text or ""
    if context.request_context_usage is not None:
        context.request_context_usage(editor_text)
    if replay_messages is not None:
        print_session_scrollback(context.scrollback_console, replay_messages)
    context.invalidate_prompt()
    return updated_session
