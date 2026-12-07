"""Prompt-toolkit bottom toolbar formatting."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from yoke.cli.interactive.common import PendingPrompt, format_pending_summary
from yoke.cli.render import truncate_cli_text
from yoke.cli.render.theme import (
    format_token_count,
    show_gauge,
    show_timer,
    show_tokens,
    show_tool_count,
    show_turn_number,
)


@dataclass(frozen=True, slots=True)
class ToolbarState:
    """Typed snapshot of all values rendered in the prompt bottom toolbar."""

    worker_active: bool
    stop_pending: bool
    status_message: str
    pending_prompts: Sequence[str | PendingPrompt]
    pending_images: Sequence[str] = ()
    context_usage: str | None = None
    context_usage_percent: int | None = None
    context_input_tokens: int | None = None
    context_max_tokens: int | None = None
    provider_model: str | None = None
    root_label: str | None = None
    session_title: str | None = None
    spinner_frame: str | None = None
    columns: int | None = None
    turn_elapsed_seconds: float | None = None
    turn_tool_count: int = 0
    turn_input_tokens: int | None = None
    turn_output_tokens: int | None = None
    turn_reasoning_tokens: int | None = None
    turn_number: int | None = None


type _Fragments = list[tuple[str, str]]


def format_bottom_toolbar(toolbar: ToolbarState) -> _Fragments:
    """Format the prompt-toolkit toolbar as styled fragments."""
    fragments: _Fragments = []
    line: _Fragments = []
    _append_pending_lines(fragments, toolbar)
    _append_status(line, toolbar)
    if toolbar.worker_active and not toolbar.stop_pending:
        _append_metrics(line, toolbar)
    _append_context(line, toolbar)
    _append_identity(line, toolbar)
    _append_title(line, toolbar)
    line.append(("", " "))
    fragments.extend((style or "class:bottom-toolbar", text) for style, text in line)
    return fragments


def _append_pending_lines(fragments: _Fragments, toolbar: ToolbarState) -> None:
    for index, prompt in enumerate(toolbar.pending_prompts, start=1):
        if isinstance(prompt, PendingPrompt):
            text = prompt.prompt
            label = "steering" if prompt.kind == "steering" else "queued"
            if prompt.paused:
                label = (
                    f"paused ({prompt.pause_cause})" if prompt.pause_cause else "paused"
                )
        else:
            text, label = prompt, "queued"
        fragments.append(
            (
                "class:bottom-toolbar.queue",
                f" {label} {index}: {truncate_cli_text(text, 72)} \n",
            )
        )
    for image_line in toolbar.pending_images:
        fragments.append(("class:bottom-toolbar", f"{image_line}\n"))


def _append_status(line: _Fragments, toolbar: ToolbarState) -> None:
    if toolbar.worker_active:
        if toolbar.stop_pending:
            cancel_status = (
                toolbar.status_message
                if toolbar.status_message.startswith("Cancelling ")
                else "Cancelling model request"
            )
            line.append(("class:bottom-toolbar.cancel", f" {cancel_status}..."))
            return
        frame = toolbar.spinner_frame or "⠋"
        line.append(("class:bottom-toolbar.spinner", f" {frame} "))
        line.append(
            ("class:bottom-toolbar.status", toolbar.status_message or "Thinking")
        )
        if summary := format_pending_summary(toolbar.pending_prompts):
            line.append(("class:bottom-toolbar.queue", summary))
    elif toolbar.pending_prompts:
        summary = format_pending_summary(toolbar.pending_prompts)
        line.append(("", summary.removeprefix(" · ")))


def _append_metrics(line: _Fragments, toolbar: ToolbarState) -> None:
    if toolbar.turn_number is not None and show_turn_number():
        _sep(line)
        line.append(("class:bottom-toolbar.timer", f"#{toolbar.turn_number}"))
    if show_tokens() and (
        toolbar.turn_input_tokens is not None or toolbar.turn_output_tokens is not None
    ):
        _sep(line)
        parts: list[str] = []
        if toolbar.turn_input_tokens is not None:
            parts.append(f"↓{format_token_count(toolbar.turn_input_tokens)}")
        if toolbar.turn_output_tokens is not None:
            parts.append(f"↑{format_token_count(toolbar.turn_output_tokens)}")
        if toolbar.turn_reasoning_tokens:
            parts.append(f"⚡{format_token_count(toolbar.turn_reasoning_tokens)}")
        line.append(("class:bottom-toolbar.tokens", " ".join(parts)))
    if show_timer() and toolbar.turn_elapsed_seconds is not None:
        _sep(line)
        line.append(
            (
                "class:bottom-toolbar.timer",
                _format_elapsed(toolbar.turn_elapsed_seconds),
            )
        )
    if show_tool_count() and toolbar.turn_tool_count > 0:
        _sep(line)
        label = "tool" if toolbar.turn_tool_count == 1 else "tools"
        line.append(
            ("class:bottom-toolbar.tools", f"{toolbar.turn_tool_count} {label}")
        )


def _append_context(line: _Fragments, toolbar: ToolbarState) -> None:
    if not show_gauge() or (
        toolbar.context_usage_percent is None and not toolbar.context_usage
    ):
        return
    _sep(line)
    line.append(("class:bottom-toolbar.gauge.text", toolbar.context_usage or ""))
    if (
        toolbar.context_usage_percent is not None
        and toolbar.context_input_tokens is not None
        and toolbar.context_max_tokens is not None
        and show_tokens()
    ):
        used = format_token_count(toolbar.context_input_tokens)
        limit = format_token_count(toolbar.context_max_tokens)
        line.append(("class:bottom-toolbar.gauge.text", f" ({used}/{limit})"))


def _append_identity(line: _Fragments, toolbar: ToolbarState) -> None:
    parts = [part for part in (toolbar.provider_model, toolbar.root_label) if part]
    if not parts:
        return
    _sep(line)
    line.append(("class:bottom-toolbar.identity", " · ".join(parts)))


def _append_title(line: _Fragments, toolbar: ToolbarState) -> None:
    title = " ".join((toolbar.session_title or "").split())
    if not title or toolbar.columns is None or toolbar.columns <= 0:
        return
    left_width = _text_width("".join(text for _style, text in line))
    available = toolbar.columns - left_width - 3
    if available < 8:
        return
    title_text = _truncate_display_text(title, available)
    if title_text:
        padding = max(2, toolbar.columns - left_width - _text_width(title_text) - 1)
        line.append(("", " " * padding))
        line.append(("class:bottom-toolbar.title", title_text))


def _sep(line: _Fragments) -> None:
    line.append(("", " · " if line else " "))


def _format_elapsed(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f}s"
    return f"{int(seconds // 60)}m{int(seconds % 60):02d}s"


def _truncate_display_text(text: str, max_width: int) -> str:
    if _text_width(text) <= max_width:
        return text
    if max_width <= 3:
        return ""
    result = ""
    for char in text:
        candidate = f"{result}{char}"
        if _text_width(f"{candidate}...") > max_width:
            break
        result = candidate
    return f"{result.rstrip()}..."


def _text_width(text: str) -> int:
    try:
        from prompt_toolkit.formatted_text.utils import fragment_list_width
    except ImportError:
        return len(text)
    return fragment_list_width([("", text)])
