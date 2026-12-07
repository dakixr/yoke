"""Prompt-toolkit turn, compaction, and cancellation controller."""

from __future__ import annotations

import time
from collections.abc import Callable
from threading import Event, Lock, Thread
from typing import Literal

import httpx

from yoke.agent.models import Message
from yoke.cli.backend.daemon import DaemonSessionBackend
from yoke.cli.backend.session_view import SessionView
from yoke.cli.backend.values import ActiveSessionRef
from yoke.cli.interactive.common import (
    Compaction,
    Idle,
    PromptCliState,
    Running,
    TurnFailure,
    TurnStopped,
    TurnSuccess,
    session_busy,
    session_resume_notice,
)
from yoke.cli.interactive.prompt.scrollback import ScrollbackSink
from yoke.cli.interactive.prompt.turns import (
    emit_turn_summary,
    finish_prompt_turn,
    handle_prompt_turn_outcome,
    run_prompt_turn,
)
from yoke.cli.interactive.renderer import PromptToolkitLiveRenderer
from yoke.cli.interactive.turn_renderer import make_turn_scoped_renderer_factory
from yoke.cli.render import format_compaction_note


class PromptController:
    """Cohesive controller for prompt-toolkit turns, compaction, and cancellation."""

    def __init__(
        self,
        *,
        state: PromptCliState,
        agent: DaemonSessionBackend,
        active_session_ref: ActiveSessionRef,
        renderer: PromptToolkitLiveRenderer,
        state_lock: Lock,
        request_context_usage: Callable[[str], None],
        invalidate_prompt: Callable[[], None],
        update_status: Callable[[str], None],
        scrollback: ScrollbackSink,
        retire_tool_traces: Callable[[int], None] | None = None,
    ) -> None:
        self._state = state
        self._agent = agent
        self._session_ref = active_session_ref
        self._renderer = renderer
        self._state_lock = state_lock
        self._request_context_usage = request_context_usage
        self._invalidate_prompt = invalidate_prompt
        self._update_status = update_status
        self._scrollback = scrollback
        self._retire_traces = retire_tool_traces or (lambda _turn_id: None)
        self._turn_renderer_factory = make_turn_scoped_renderer_factory(
            state=state,
            state_lock=state_lock,
            renderer=renderer,
        )

    def request_exit(self) -> None:
        """Mark shutdown requested, stop any active turn, and emit resume notice."""
        with self._state_lock:
            self._state.shutdown_requested = True
        stopped = self.stop_active_turn()
        with self._state_lock:
            outcome_finishing = self._state.worker is not None
        if stopped or not outcome_finishing:
            self._emit_exit_notice()
        self._update_status("Stopping")

    def resume_queue(self) -> None:
        """Resume a held daemon prompt queue off the UI thread."""
        Thread(
            target=self._agent.resume_queue,
            daemon=True,
            name="yoke-cli-resume",
        ).start()

    def start_turn(
        self,
        prompt: str,
        user_message: Message | None = None,
        *,
        continuation: bool = False,
        delivery: Literal["queue", "steer"] = "queue",
    ) -> Thread:
        """Start one background turn worker and record its ``Running`` phase."""
        stop_event = Event()
        active_user_message = user_message or Message.user(prompt)
        with self._session_ref.value.save_lock, self._state_lock:
            self._state.active_turn_id += 1
            turn_id = self._state.active_turn_id
            if not continuation or self._state.turn_start_time is None:
                self._state.turn_start_time = time.monotonic()
                self._state.turn_tool_count = 0
                self._state.turn_input_tokens = None
                self._state.turn_output_tokens = None
                self._state.turn_reasoning_tokens = None

        def on_submitted(input_id: str) -> None:
            with self._state_lock:
                self._state.rendering_inputs[turn_id] = input_id

        def on_finished(input_id: str) -> None:
            with self._state_lock:
                self._state.rendering_inputs.pop(turn_id, None)
                self._state.fenced_inputs.discard(input_id)
                self._state.abandoned_turn_ids.discard(turn_id)

        thread = Thread(
            target=run_prompt_turn,
            kwargs={
                "turn_id": turn_id,
                "prompt": prompt,
                "agent": self._agent,
                "user_message": active_user_message,
                "handle_outcome": self._handle_outcome,
                "turn_renderer_factory": self._turn_renderer_factory,
                "delivery": delivery,
                "on_submitted": on_submitted,
                "on_finished": on_finished,
            },
            daemon=True,
        )
        with self._state_lock:
            self._state.phase = Running(
                turn_id=turn_id,
                worker=thread,
                stop_event=stop_event,
            )
        thread.start()
        self._request_context_usage(prompt)
        self._scrollback.emit("user", prompt)
        return thread

    def start_compaction(self) -> Thread:
        """Run forced compaction in the active-worker slot."""
        self._scrollback.emit("notice", "Compacting conversation...")
        with self._state_lock:
            message_snapshot = list(self._state.messages)
            current_session = self._session_ref.value
        entries_snapshot = current_session.active_entries()

        def run_compaction() -> None:
            try:
                compacted = self._agent.compact(
                    message_snapshot,
                    conversation_entries=entries_snapshot,
                )
                if compacted is None:
                    self._scrollback.emit("notice", "Nothing to compact right now.")
                else:
                    with self._state_lock:
                        self._state.messages = compacted.messages
                    self._scrollback.emit(
                        "notice", format_compaction_note(compacted.payload)
                    )
            except (ValueError, OSError, httpx.HTTPError) as exc:
                self._scrollback.emit("error", f"Compaction failed: {exc}")
            self._finish_turn()

        thread = Thread(target=run_compaction, daemon=True)
        with self._state_lock:
            self._state.phase = Compaction(worker=thread)
        self._update_status("Compacting conversation...")
        thread.start()
        return thread

    def stop_active_turn(self) -> bool:
        """Fence local rendering and request interruption of the active turn."""
        with self._state_lock:
            if not session_busy(self._state) and not (
                self._state.view and self._state.view.running
            ):
                return False
            view = self._state.view
            input_id = _active_view_input_id(view)
            if view is not None and input_id is None:
                return False
            summary_args = (
                self._state.turn_start_time,
                self._state.turn_tool_count,
                self._state.turn_input_tokens,
                self._state.turn_output_tokens,
            )
            self._retire_if_matching(view, input_id, status_message="")
        if view is None:
            self._agent.interrupt()
        else:
            Thread(
                target=lambda: self._agent.stop_input(input_id),
                daemon=True,
                name="yoke-cli-stop",
            ).start()
        self._scrollback.emit(
            "notice",
            "Stopped current turn. Send a correction to continue from here.",
        )
        emit_turn_summary(self._renderer, *summary_args, always=True)
        self._invalidate_prompt()
        return True

    def steer_active_turn(
        self,
        prompt: str,
        user_message: Message | None = None,
    ) -> bool:
        """Fence local rendering and submit a steering turn."""
        with self._state_lock:
            if not session_busy(self._state):
                return False
            view = self._state.view
            input_id = _active_view_input_id(view)
            self._retire_if_matching(view, input_id, status_message="Steering")
        self.start_turn(prompt, user_message, continuation=True, delivery="steer")
        self._scrollback.emit("notice", "Model steered.")
        self._invalidate_prompt()
        return True

    def _retire_if_matching(
        self,
        view: SessionView | None,
        input_id: str | None,
        *,
        status_message: str,
    ) -> None:
        stop_event = self._state.active_stop_request
        if stop_event is None:
            return
        if (
            view is not None
            and self._state.rendering_inputs.get(self._state.active_turn_id) != input_id
        ):
            return
        if input_id is not None:
            self._state.fenced_inputs.add(input_id)
        stop_event.set()
        self._state.abandoned_turn_ids.add(self._state.active_turn_id)
        self._retire_traces(self._state.active_turn_id)
        self._state.phase = Idle()
        self._state.status_message = status_message

    def _handle_outcome(
        self,
        turn_id: int,
        outcome: TurnSuccess | TurnFailure | TurnStopped,
    ) -> None:
        if (
            handle_prompt_turn_outcome(
                turn_id=turn_id,
                outcome=outcome,
                state=self._state,
                state_lock=self._state_lock,
                renderer=self._renderer,
                scrollback=self._scrollback,
            )
            is None
        ):
            return
        with self._state_lock:
            if turn_id != self._state.active_turn_id:
                return
        self._finish_turn()

    def _finish_turn(self) -> None:
        should_finish = finish_prompt_turn(
            state=self._state,
            state_lock=self._state_lock,
            active_session=self._session_ref.value,
            request_context_usage=self._request_context_usage,
        )
        if should_finish:
            self._emit_exit_notice()
            self._invalidate_prompt()
            return
        self._update_status("")
        self._invalidate_prompt()

    def _emit_exit_notice(self) -> None:
        with self._state_lock:
            if self._state.exit_notice_emitted:
                return
            self._state.exit_notice_emitted = True
        self._scrollback.emit(
            "notice", session_resume_notice(self._session_ref.value.id)
        )


PromptToolkitControl = PromptController


def create_prompt_toolkit_control(
    *,
    state: PromptCliState,
    agent: DaemonSessionBackend,
    active_session_ref: ActiveSessionRef,
    renderer: PromptToolkitLiveRenderer,
    state_lock: Lock,
    request_context_usage: Callable[[str], None],
    invalidate_prompt: Callable[[], None],
    update_status: Callable[[str], None],
    scrollback: ScrollbackSink,
    retire_tool_traces: Callable[[int], None] | None = None,
) -> PromptController:
    """Create a ``PromptController`` for one interactive session."""
    return PromptController(
        state=state,
        agent=agent,
        active_session_ref=active_session_ref,
        renderer=renderer,
        state_lock=state_lock,
        request_context_usage=request_context_usage,
        invalidate_prompt=invalidate_prompt,
        update_status=update_status,
        scrollback=scrollback,
        retire_tool_traces=retire_tool_traces,
    )


def _active_view_input_id(view: SessionView | None) -> str | None:
    if view is None:
        return None
    running = view.running
    if running is not None:
        return running.id
    return view.runtime.input_id
