"""Fullscreen prompt queue manager for prompt-toolkit mode."""

from __future__ import annotations

import textwrap
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from prompt_toolkit.key_binding import KeyBindingsBase

if TYPE_CHECKING:
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent

from yoke.cli.interactive.common import PendingPrompt
from yoke.cli.runtime.terminal_output_gate import (
    suppress_terminal_output_for_fullscreen,
)
from yoke.session.queue import move_queue_item


@dataclass(slots=True)
class QueueManagerState:
    """Mutable queue manager UI state."""

    prompts: list[PendingPrompt]
    selected_index: int = 0
    notice: str = ""


@dataclass(frozen=True, slots=True)
class _QueueManagerEditRequest:
    """Request to edit an item after the fullscreen app exits."""

    index: int


def open_queue_manager(
    prompts: Sequence[PendingPrompt],
    *,
    edit_prompt: Callable[[PendingPrompt], PendingPrompt | None],
) -> list[PendingPrompt] | None:
    """Open a fullscreen queue manager and return updated prompts."""
    state = QueueManagerState(prompts=[prompt.copy_for_queue() for prompt in prompts])
    changed = False
    with suppress_terminal_output_for_fullscreen():
        while True:
            result = _run_queue_manager(state, prompts=prompts, changed=changed)
            if isinstance(result, _QueueManagerEditRequest):
                if result.index >= len(state.prompts):
                    state.notice = "Queue item no longer exists."
                    continue
                edited = edit_prompt(state.prompts[result.index])
                if edited is None:
                    state.notice = "Edit cancelled."
                    continue
                state.prompts[result.index] = edited
                state.selected_index = result.index
                state.notice = "Saved queue item."
                changed = True
                continue
            return result


type _KeyHandler = Callable[[KeyPressEvent], None]


class _QueueManagerController:
    """Own the queue edits made during one fullscreen manager run."""

    def __init__(
        self,
        state: QueueManagerState,
        *,
        prompts: Sequence[PendingPrompt],
        changed: bool,
    ) -> None:
        self._state = state
        self._original = prompts
        self._changed = changed

    def bind(self, key_bindings: KeyBindings) -> None:
        """Register every queue manager key in its established order."""
        handlers: tuple[tuple[tuple[tuple[str, ...], ...], _KeyHandler], ...] = (
            ((("j",), ("down",)), self._move_down),
            ((("k",), ("up",)), self._move_up),
            ((("e",), ("enter",)), self._edit),
            ((("delete",), ("d",)), self._delete),
            ((("p",),), self._promote),
            ((("s",),), self._toggle_steering),
            ((("space",),), self._toggle_paused),
            ((("escape", "up"), ("c-k",)), self._move_item_up),
            ((("escape", "down"), ("c-j",)), self._move_item_down),
            ((("c-c",), ("escape",)), self._cancel),
            ((("c-q",), ("q",)), self._save_and_close),
        )
        for sequences, handler in handlers:
            for keys in sequences:
                key_bindings.add(*keys)(handler)

    def _selected_prompt(self) -> PendingPrompt | None:
        state = self._state
        if not state.prompts:
            return None
        state.selected_index = min(state.selected_index, len(state.prompts) - 1)
        return state.prompts[state.selected_index]

    def _mutate(self, message: str) -> None:
        self._changed = True
        self._state.notice = message

    def _move_down(self, event: KeyPressEvent) -> None:
        state = self._state
        if state.prompts:
            state.selected_index = min(len(state.prompts) - 1, state.selected_index + 1)
        event.app.invalidate()

    def _move_up(self, event: KeyPressEvent) -> None:
        self._state.selected_index = max(0, self._state.selected_index - 1)
        event.app.invalidate()

    def _edit(self, event: KeyPressEvent) -> None:
        selected = self._selected_prompt()
        if selected is None:
            self._state.notice = "Queue is empty."
            event.app.invalidate()
            return
        event.app.exit(result=_QueueManagerEditRequest(self._state.selected_index))

    def _delete(self, event: KeyPressEvent) -> None:
        state = self._state
        if self._selected_prompt() is None:
            return
        state.prompts.pop(state.selected_index)
        state.selected_index = max(0, min(state.selected_index, len(state.prompts) - 1))
        self._mutate("Deleted queue item.")
        event.app.invalidate()

    def _promote(self, event: KeyPressEvent) -> None:
        state = self._state
        if self._selected_prompt() is None:
            return
        move_queue_item(state.prompts, state.selected_index, 0)
        state.selected_index = 0
        self._mutate("Promoted item to next.")
        event.app.invalidate()

    def _toggle_steering(self, event: KeyPressEvent) -> None:
        state = self._state
        selected = self._selected_prompt()
        if selected is None:
            return
        selected.kind = "queued" if selected.kind == "steering" else "steering"
        if selected.kind == "steering":
            state.prompts.pop(state.selected_index)
            state.prompts.insert(_first_non_steering_index(state.prompts), selected)
            state.selected_index = state.prompts.index(selected)
        self._mutate(f"Marked item as {selected.kind}.")
        event.app.invalidate()

    def _toggle_paused(self, event: KeyPressEvent) -> None:
        selected = self._selected_prompt()
        if selected is None:
            return
        selected.paused = not selected.paused
        self._mutate("Paused item." if selected.paused else "Resumed item.")
        event.app.invalidate()

    def _move_item_up(self, event: KeyPressEvent) -> None:
        state = self._state
        if state.selected_index <= 0:
            return
        index = state.selected_index
        move_queue_item(state.prompts, index, index - 1)
        state.selected_index -= 1
        self._mutate("Moved item up.")
        event.app.invalidate()

    def _move_item_down(self, event: KeyPressEvent) -> None:
        state = self._state
        if state.selected_index >= len(state.prompts) - 1:
            return
        index = state.selected_index
        move_queue_item(state.prompts, index, index + 1, after=True)
        state.selected_index += 1
        self._mutate("Moved item down.")
        event.app.invalidate()

    def _cancel(self, event: KeyPressEvent) -> None:
        event.app.exit(result=None)

    def _save_and_close(self, event: KeyPressEvent) -> None:
        event.app.exit(
            result=self._state.prompts if self._changed else list(self._original)
        )


def _run_queue_manager(
    state: QueueManagerState,
    *,
    prompts: Sequence[PendingPrompt],
    changed: bool,
) -> list[PendingPrompt] | _QueueManagerEditRequest | None:
    """Run one queue manager application instance."""
    from prompt_toolkit.application import Application
    from prompt_toolkit.formatted_text import HTML
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import Layout
    from prompt_toolkit.layout.containers import Window
    from prompt_toolkit.layout.controls import FormattedTextControl

    key_bindings = KeyBindings()
    _QueueManagerController(state, prompts=prompts, changed=changed).bind(key_bindings)

    def formatted_rows() -> HTML:
        return HTML(render_queue_manager_html(state))

    control = FormattedTextControl(formatted_rows, focusable=True)
    app: Application[list[PendingPrompt] | _QueueManagerEditRequest | None] = (
        Application(
            layout=Layout(Window(content=control, always_hide_cursor=True)),
            key_bindings=key_bindings,
            full_screen=True,
            mouse_support=False,
        )
    )
    with (
        suppress(EOFError, KeyboardInterrupt),
        suppress_terminal_output_for_fullscreen(),
    ):
        return app.run()
    return None


def edit_queue_prompt(prompt: PendingPrompt) -> PendingPrompt | None:
    """Edit one queue item using prompt-toolkit's multiline prompt."""
    from prompt_toolkit import PromptSession

    key_bindings = queue_edit_key_bindings()
    session: PromptSession[str] = PromptSession(multiline=True)
    with suppress(EOFError, KeyboardInterrupt):
        with suppress_terminal_output_for_fullscreen():
            edited = session.prompt(
                "edit queued prompt \u203a ",
                default=prompt.prompt,
                key_bindings=key_bindings,
                bottom_toolbar=("Enter saves · Ctrl+J newline · Ctrl+C cancels"),
            )
        if not edited.strip():
            return None
        updated = prompt.copy_for_queue()
        updated.prompt = edited
        if updated.user_message is not None:
            updated.user_message = None
        return updated
    return None


def queue_edit_key_bindings() -> KeyBindingsBase:
    """Return key bindings for the queue item editor."""
    from prompt_toolkit.key_binding import KeyBindings

    key_bindings = KeyBindings()

    @key_bindings.add("enter")
    def _save(event: KeyPressEvent) -> None:
        event.current_buffer.validate_and_handle()

    @key_bindings.add("c-j")
    def _insert_newline(event: KeyPressEvent) -> None:
        event.current_buffer.insert_text("\n")

    return key_bindings


def _first_non_steering_index(prompts: list[PendingPrompt]) -> int:
    """Return where a newly steering prompt should be inserted."""
    for index, prompt in enumerate(prompts):
        if prompt.kind != "steering" or prompt.paused:
            return index
    return len(prompts)


def render_queue_manager_html(state: QueueManagerState) -> str:
    """Render the queue manager as prompt-toolkit HTML."""
    lines = [
        "<b>Prompt Queue</b>",
        "<ansidim>↑/↓ select · Enter/e edit · d delete · p promote · "
        "s steering · Space pause · Alt+↑/↓ move · q save</ansidim>",
        "",
    ]
    if not state.prompts:
        lines.append("<ansidim>No queued prompts.</ansidim>")
    for index, prompt in enumerate(state.prompts, start=1):
        selected = index - 1 == state.selected_index
        marker = "▶" if selected else " "
        state_label = "paused" if prompt.paused else prompt.kind
        preview = _escape(_preview(prompt.prompt, 88))
        line = f"{marker} {index}. [{state_label}] {preview}"
        if selected:
            line = f"<reverse>{line}</reverse>"
        lines.append(line)
    selected = state.prompts[state.selected_index] if state.prompts else None
    lines.append("")
    lines.append("<b>Preview</b>")
    if selected is None:
        lines.append("<ansidim>Nothing selected.</ansidim>")
    else:
        lines.extend(_escape(line) for line in _wrap(selected.prompt, 100)[:18])
    if state.notice:
        lines.append("")
        lines.append(f"<ansiyellow>{_escape(state.notice)}</ansiyellow>")
    return "\n".join(lines)


def _preview(text: str, limit: int) -> str:
    normalized = " ".join(text.split())
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 1].rstrip() + "…"


def _wrap(text: str, width: int) -> list[str]:
    rows: list[str] = []
    for line in text.splitlines() or [""]:
        rows.extend(textwrap.wrap(line, width=width) or [""])
    return rows


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
