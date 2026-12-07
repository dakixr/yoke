"""Prompt-toolkit interactive CLI controller."""

from __future__ import annotations

import sys
from collections.abc import Callable
from threading import Lock
from typing import TYPE_CHECKING, cast

from yoke.agent.models import Message
from yoke.cli.backend.daemon import DaemonActiveSession, DaemonSessionBackend
from yoke.cli.backend.daemon.queue import load_prompt_queue_state
from yoke.cli.backend.values import ActiveSessionRef
from yoke.cli.config import CLIArgs
from yoke.cli.image_input import ImageAttachment, resolve_image_path
from yoke.cli.interactive.common import (
    PromptCliState,
    estimate_context_usage_text,
    format_context_usage_text,
)
from yoke.cli.interactive.completion import SlashCommandCompleter
from yoke.cli.interactive.completion.layout import (
    configure_prompt_session_completion_menu,
)
from yoke.cli.interactive.prompt.clipboard import (
    ClipboardPasteResult,
    start_clipboard_paste,
)
from yoke.cli.interactive.prompt.context_usage import ContextUsageWorker
from yoke.cli.interactive.prompt.control import PromptController
from yoke.cli.interactive.prompt.inspectors import create_inspector_launchers
from yoke.cli.interactive.prompt.keys import (
    cycle_prompt_thinking_effort,
    insert_attachment_reference,
    register_prompt_toolkit_key_bindings,
)
from yoke.cli.interactive.prompt.lifecycle import (
    PromptLifecycleConfig,
    run_persistent_prompt_application,
)
from yoke.cli.interactive.prompt.loop import (
    persist_prompt_exit_state,
    process_prompt_toolkit_prompt,
)
from yoke.cli.interactive.prompt.paste import (
    patch_prompt_toolkit_input_for_multiline_paste,
)
from yoke.cli.interactive.prompt.rendering import (
    build_prompt_toolbar,
    initialize_prompt_toolkit_session,
)
from yoke.cli.interactive.prompt.scrollback import BatchedScrollback
from yoke.cli.interactive.prompt.summary import format_turn_summary
from yoke.cli.interactive.prompt.win32 import (
    patch_prompt_toolkit_win32_executor_shutdown,
)
from yoke.cli.interactive.queue.mutations import (
    attach_pending_image,
)
from yoke.cli.interactive.queue.mutations import (
    remove_pending_image as persist_remove_pending_image,
)
from yoke.cli.interactive.renderer import PromptToolkitLiveRenderer
from yoke.cli.interactive.session_observer import SessionObserver
from yoke.cli.interactive.tool_inspector import ToolTraceStore
from yoke.cli.path_display import format_root_label
from yoke.cli.render import OutputStream, build_console

if TYPE_CHECKING:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.input.base import Input
    from prompt_toolkit.output.base import Output

    from yoke.cli.backend.session_view import SessionView

_SPINNER_FRAMES = ("▰▱▱", "▱▰▱", "▱▱▰", "▱▰▱")


class PromptApp:
    """Cohesive owner for one interactive prompt-toolkit CLI session."""

    def __init__(
        self,
        agent: DaemonSessionBackend,
        session_messages: list[Message],
        *,
        active_session: DaemonActiveSession,
        pt_input: Input | None = None,
        pt_output: Output | None = None,
        on_app_created: Callable[[object], None] | None = None,
    ) -> None:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.key_binding import KeyBindings

        self._agent = agent
        self._state_lock = Lock()
        self._session_ref = ActiveSessionRef(active_session)
        self._root_label = format_root_label(active_session.root)
        self._tool_trace_store = ToolTraceStore()

        restored = load_prompt_queue_state(active_session)
        provider_effort, _levels = agent.thinking()
        self._state = PromptCliState(
            messages=list(session_messages),
            view=agent.view_store.view,
            pending_prompts=restored.prompts,
            pending_images=restored.pending_images,
            queue_revision=restored.revision,
            queue_session_id=active_session.id,
            thinking_effort=(
                provider_effort
                if isinstance(provider_effort, str) and provider_effort.strip()
                else None
            ),
        )

        self._prompt_session: PromptSession[str] = PromptSession(
            input=pt_input,
            output=pt_output,
            erase_when_done=True,
        )
        patch_prompt_toolkit_input_for_multiline_paste(self._prompt_session, pt_input)
        if on_app_created is not None:
            on_app_created(self._prompt_session)

        self._scrollback_console = build_console(cast(OutputStream, sys.stdout))
        self._scrollback = BatchedScrollback(self._scrollback_console)
        self._context_worker = ContextUsageWorker(
            state=self._state,
            state_lock=self._state_lock,
            estimate=self._estimate_context,
            invalidate=self._invalidate,
        )
        self._context_worker.submit("")
        self._renderer = PromptToolkitLiveRenderer(
            begin_tool_block=lambda: None,
            emit_tool_response_divider=lambda: self._scrollback.emit("divider"),
            emit_tool=lambda text, failed: self._scrollback.emit(
                "tool", text, failed=failed
            ),
            emit_agent=lambda text: self._scrollback.emit("agent", text),
            emit_commentary=lambda text: self._scrollback.emit("commentary", text),
            emit_error=lambda text: self._scrollback.emit("error", text),
            emit_notice=lambda text: self._scrollback.emit("notice", text),
            emit_warning=lambda text: self._scrollback.emit("warning", text),
            set_status=self._update_status,
            set_context_usage=self._update_context_usage,
            set_context_details=self._update_context_details,
            set_turn_tokens=self._update_turn_tokens,
            increment_tool_count=self._increment_tool_count,
            emit_turn_summary=self._emit_turn_summary,
            record_tool_event=self._tool_trace_store.record_event,
        )
        self._control = PromptController(
            state=self._state,
            agent=agent,
            active_session_ref=self._session_ref,
            renderer=self._renderer,
            state_lock=self._state_lock,
            request_context_usage=self._context_worker.submit,
            invalidate_prompt=self._invalidate,
            update_status=self._update_status,
            scrollback=self._scrollback,
            retire_tool_traces=self._tool_trace_store.retire_turn,
        )
        self._show_tool_inspector, self._show_process_inspector = (
            create_inspector_launchers(
                agent=agent,
                prompt_session=self._prompt_session,
                trace_store=self._tool_trace_store,
            )
        )
        self._key_bindings = KeyBindings()
        register_prompt_toolkit_key_bindings(
            self._key_bindings,
            state=self._state,
            stop_active_turn=self._control.stop_active_turn,
            remove_last_image=self._remove_pending_image,
            cycle_thinking_effort=self._cycle_thinking_effort,
            request_clipboard_paste=self._request_clipboard_paste,
            open_tool_inspector=self._show_tool_inspector,
            open_process_inspector=self._show_process_inspector,
            open_model_selector=self._preserve_editor_text,
            open_tree_selector=self._preserve_editor_text,
            open_queue_manager=self._preserve_editor_text,
            update_status=self._update_status,
            resume_queue=self._control.resume_queue,
        )

    def run(
        self,
        *,
        replay_session: bool = False,
        replay_messages: list[Message] | None = None,
        replay_notice: str | None = None,
    ) -> int:
        """Observe daemon events, seed scrollback, and run the prompt app."""
        unsubscribe_view = self._agent.view_store.subscribe(self._update_view)
        with SessionObserver(
            self._agent,
            renderer=self._renderer,
            user=lambda text: self._scrollback.emit("user", text),
            output=self._renderer.print_agent_output,
            notice=lambda text: self._scrollback.emit("notice", text),
            messages=self._set_remote_messages,
            on_title=self._update_title,
        ):
            initialize_prompt_toolkit_session(
                state=self._state,
                replay_session=replay_session,
                replay_messages=replay_messages,
                replay_notice=replay_notice,
                scrollback_console=self._scrollback_console,
                start_turn=self._control.start_turn,
            )
            configure_prompt_session_completion_menu(self._prompt_session)
            bottom_toolbar = build_prompt_toolbar(
                state=self._state,
                state_lock=self._state_lock,
                provider_model_text=self._agent.provider_label,
                session_title_text=lambda: self._session_ref.value.title,
                spinner_frames=_SPINNER_FRAMES,
                root_label=self._root_label,
            )
            try:
                return run_persistent_prompt_application(
                    PromptLifecycleConfig(
                        state=self._state,
                        state_lock=self._state_lock,
                        prompt_session=self._prompt_session,
                        completer=SlashCommandCompleter(
                            skill_provider=self._agent.available_skills
                        ),
                        key_bindings=self._key_bindings,
                        bottom_toolbar=bottom_toolbar,
                        scrollback=self._scrollback,
                        process_submission=self._process_submission,
                        persist_exit=self._persist_exit,
                        request_exit=self._control.request_exit,
                        session_title=lambda: self._session_ref.value.title,
                    )
                )
            finally:
                unsubscribe_view()

    def _invalidate(self) -> None:
        self._prompt_session.app.invalidate()

    def _estimate_context(self, prompt: str = "") -> str | None:
        with self._state_lock:
            snapshot = list(self._state.messages)
            current = self._session_ref.value
        return estimate_context_usage_text(
            self._agent,
            prompt,
            snapshot,
            conversation_entries=current.active_entries(),
        )

    def _update_status(self, message: str) -> None:
        with self._state_lock:
            self._state.status_message = message
        self._invalidate()

    def _update_context_usage(self, usage_text: str | None) -> None:
        with self._state_lock:
            self._state.context_usage_text = usage_text
        self._invalidate()

    def _update_context_details(self, details: dict[str, int | None]) -> None:
        with self._state_lock:
            self._state.context_usage_percent = details.get("usage_percent")
            self._state.context_input_tokens = details.get("input_tokens")
            self._state.context_max_tokens = details.get("max_tokens")
        self._invalidate()

    def _update_turn_tokens(self, tokens: dict[str, int | None]) -> None:
        with self._state_lock:
            self._state.turn_input_tokens = tokens.get("input_tokens")
            self._state.turn_output_tokens = tokens.get("output_tokens")
            self._state.turn_reasoning_tokens = tokens.get("reasoning_tokens")
        self._invalidate()

    def _increment_tool_count(self) -> None:
        with self._state_lock:
            self._state.turn_tool_count += 1
        self._invalidate()

    def _emit_turn_summary(self, summary: dict[str, object]) -> None:
        if (text := format_turn_summary(summary)) is not None:
            self._scrollback.emit("summary", text)

    def _preserve_editor_text(self, text: str) -> None:
        with self._state_lock:
            self._state.next_editor_text = text

    def _attach_image(self, attachment: ImageAttachment) -> None:
        attach_pending_image(
            state=self._state,
            state_lock=self._state_lock,
            active_session=self._session_ref.value,
            attachment=attachment,
        )
        self._update_status(f"Attached image: {attachment.label}")

    def _remove_pending_image(self, index: int = -1) -> None:
        removed = persist_remove_pending_image(
            state=self._state,
            state_lock=self._state_lock,
            active_session=self._session_ref.value,
            index=index,
        )
        if removed is None:
            return
        self._update_status(
            f"Removed image attachment: {removed.label}. "
            "Edit its prompt reference if needed."
        )
        self._invalidate()

    def _request_clipboard_paste(self, buffer: Buffer, clipboard_text: str) -> None:
        with self._state_lock:
            editor_revision = self._state.editor_revision

        def apply_result(result: ClipboardPasteResult) -> None:
            with self._state_lock:
                if self._state.editor_revision != editor_revision:
                    return
            if result.error is not None:
                self._update_status(f"Could not read clipboard: {result.error}")
                return
            attachment = result.attachment
            if attachment is None and result.text:
                try:
                    attachment = ImageAttachment(
                        path=resolve_image_path(
                            result.text, root=self._session_ref.value.root
                        )
                    )
                except ValueError:
                    buffer.insert_text(result.text)
                    self._invalidate()
                    return
            if attachment is not None:
                self._attach_image(attachment)
                insert_attachment_reference(buffer, attachment)
                self._invalidate()

        def on_result(result: ClipboardPasteResult) -> None:
            loop = self._prompt_session.app.loop
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(apply_result, result)

        start_clipboard_paste(clipboard_text, on_result=on_result)

    def _cycle_thinking_effort(self) -> str:
        current, levels = self._agent.thinking()
        next_effort = cycle_prompt_thinking_effort(current, levels)
        self._agent.set_thinking(next_effort)
        self._invalidate()
        return next_effort

    def _set_remote_messages(self, messages: list[Message]) -> None:
        with self._state_lock:
            self._state.messages = messages
        self._invalidate()

    def _update_title(self, session_id: str, title: str | None) -> None:
        with self._state_lock:
            session = self._session_ref.value
            if session.id != session_id or session.title == title:
                return
            session.record.title = title
        self._invalidate()

    def _update_view(self, view: SessionView) -> None:
        with self._state_lock:
            self._state.view = view
        self._invalidate()

    def _process_submission(self, prompt: str, action: str) -> None:
        process_prompt_toolkit_prompt(
            prompt,
            state=self._state,
            agent=self._agent,
            active_session_ref=self._session_ref,
            scrollback_console=self._scrollback_console,
            state_lock=self._state_lock,
            invalidate_prompt=self._invalidate,
            request_exit=self._control.request_exit,
            start_turn=self._control.start_turn,
            start_compaction=self._control.start_compaction,
            steer_active_turn=self._control.steer_active_turn,
            open_process_inspector=self._show_process_inspector,
            format_context_usage_text=format_context_usage_text,
            request_context_usage=self._context_worker.submit,
            on_editor_text=self._preserve_editor_text,
            submit_action=action,
        )

    def _persist_exit(self) -> None:
        persist_prompt_exit_state(
            state=self._state,
            state_lock=self._state_lock,
            agent=self._agent,
        )


def run_prompt_toolkit_cli(
    args: CLIArgs,
    agent: DaemonSessionBackend,
    session_messages: list[Message],
    *,
    active_session: DaemonActiveSession,
    pt_input: Input | None = None,
    pt_output: Output | None = None,
    on_app_created: Callable[[object], None] | None = None,
    replay_session: bool = False,
    replay_messages: list[Message] | None = None,
    replay_notice: str | None = None,
) -> int:
    """Run the prompt-toolkit interactive CLI."""
    del args
    patch_prompt_toolkit_win32_executor_shutdown()
    app = PromptApp(
        agent,
        session_messages,
        active_session=active_session,
        pt_input=pt_input,
        pt_output=pt_output,
        on_app_created=on_app_created,
    )
    return app.run(
        replay_session=replay_session,
        replay_messages=replay_messages,
        replay_notice=replay_notice,
    )
