"""Shared runtime-event parsing and CLI renderers."""

from __future__ import annotations

import os
from dataclasses import dataclass
from threading import Lock

from rich.text import Text

from yoke.cli.render.base import (
    OutputStream,
    build_console,
    format_compaction_note,
    format_tool_preview,
    format_tool_result_error,
    print_version_banner,
)
from yoke.cli.render.base import print_agent_output as print_rendered_agent_output
from yoke.cli.render.provider_events import (
    PROVIDER_WARNING_STYLE,
    format_provider_event,
    is_provider_event,
    provider_status_for_event,
)
from yoke.cli.render.scrollback import (
    print_scrollback_commentary,
    print_scrollback_notice,
    print_tool_response_divider,
)


@dataclass(frozen=True, slots=True)
class ProviderWarningEvent:
    """Provider retry, rate-limit, or recovery warning."""

    message: str
    status: str


@dataclass(frozen=True, slots=True)
class CompactionStartEvent:
    """Context compaction summarization started."""

    tokens: object

    @property
    def summary_text(self) -> str:
        return f"summarizing {self.tokens} input tokens\u2026"


@dataclass(frozen=True, slots=True)
class CompactionEndEvent:
    """Context compaction summarization finished."""

    ok: bool
    duration: object
    response_chars: object = "?"
    error: object = "unknown"

    def format_line(self, *, compact: bool = False) -> str:
        if self.ok:
            if compact:
                return f"compact: \u2713 {self.duration}s ({self.response_chars} chars)"
            return f"\u2713 done in {self.duration}s (summary: {self.response_chars} chars)"
        prefix = "compact: " if compact else ""
        return f"{prefix}\u2717 failed after {self.duration}s ({self.error})"


@dataclass(frozen=True, slots=True)
class CompactionNoteEvent:
    """Completed context compaction summary note."""

    note: str


@dataclass(frozen=True, slots=True)
class CommentaryEvent:
    """Assistant commentary phase update."""

    text: str | None


@dataclass(frozen=True, slots=True)
class ToolStartEvent:
    """Tool execution started with formatted preview."""

    preview: str


@dataclass(frozen=True, slots=True)
class ToolEndEvent:
    """Tool execution finished, with an error string if it failed."""

    error: str | None


@dataclass(frozen=True, slots=True)
class ContextUsageEvent:
    """Context window and per-turn token usage update."""

    payload: dict[str, object]


@dataclass(frozen=True, slots=True)
class StatusOnlyEvent:
    """Lifecycle event that only updates the activity status."""


type RenderEvent = (
    ProviderWarningEvent
    | CompactionStartEvent
    | CompactionEndEvent
    | CompactionNoteEvent
    | CommentaryEvent
    | ToolStartEvent
    | ToolEndEvent
    | ContextUsageEvent
    | StatusOnlyEvent
)


def parse_render_event(event: str, payload: dict[str, object]) -> RenderEvent | None:
    """Parse one raw runtime event into a typed ``RenderEvent``."""
    if is_provider_event(event):
        return ProviderWarningEvent(
            message=format_provider_event(event, payload),
            status=provider_status_for_event(event),
        )
    match event:
        case "compaction_summary_start":
            return CompactionStartEvent(
                tokens=payload.get("estimated_input_tokens", "?")
            )
        case "compaction_summary_end":
            return CompactionEndEvent(
                ok=bool(payload.get("ok", False)),
                duration=payload.get("duration_seconds", "?"),
                response_chars=payload.get("response_chars", "?"),
                error=payload.get("error", "unknown"),
            )
        case "context_compaction":
            return CompactionNoteEvent(note=format_compaction_note(payload))
        case "context_usage":
            return ContextUsageEvent(payload=payload)
        case "model_start" | "model_end":
            return StatusOnlyEvent()
        case "assistant_message":
            if payload.get("phase") != "commentary":
                return None
            content = payload.get("content")
            text = (
                content.strip()
                if isinstance(content, str) and content.strip()
                else None
            )
            return CommentaryEvent(text=text)
        case "tool_execution_start":
            tool_name = str(payload.get("tool_name", "tool"))
            return ToolStartEvent(
                preview=format_tool_preview(tool_name, payload.get("tool_arguments"))
            )
        case "tool_execution_end":
            error = (
                None
                if payload.get("ok", False)
                else (
                    format_tool_result_error(payload) or "The tool returned an error."
                )
            )
            return ToolEndEvent(error=error)
        case _:
            return None


class StatusIndicator:
    """Status and warning log renderer for headless CLI turns."""

    def __init__(
        self,
        stream: OutputStream,
        *,
        headless: bool | None = None,
    ) -> None:
        self._console = build_console(stream)
        self._enabled = not (
            bool(os.environ.get("YOKE_HEADLESS")) if headless is None else headless
        )
        self._lock = Lock()
        self._turn_has_tool_output = False

    def __enter__(self) -> StatusIndicator:
        """Reset turn output tracking."""
        with self._lock:
            self._turn_has_tool_output = False
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        """Exit the status context."""
        return

    def handle_event(self, event: str, payload: dict[str, object]) -> None:
        """Handle one agent runtime event."""
        parsed = parse_render_event(event, payload)
        if parsed is None:
            return
        match parsed:
            case ProviderWarningEvent(message=message):
                with self._lock:
                    self._console.print(
                        Text(f"warning {message}", style=PROVIDER_WARNING_STYLE)
                    )
            case CompactionStartEvent():
                self._emit_tool_line(f"compact {parsed.summary_text}", style="yellow")
            case CompactionEndEvent():
                self._print_tty_line(f"compact {parsed.format_line()}", style="yellow")
            case CompactionNoteEvent(note=note):
                self._print_tty_line(f"Note {note}", style="yellow")
            case CommentaryEvent(text=text) if text is not None:
                with self._lock:
                    if self._can_print_tty():
                        print_scrollback_commentary(self._console, text)
            case ToolStartEvent(preview=preview):
                self._emit_tool_line(preview, style="dim")
            case ToolEndEvent(error=error) if error is not None:
                self._print_tty_line(error, style="dim")
            case _:
                return

    def _can_print_tty(self) -> bool:
        return self._enabled and self._console.is_terminal

    def _print_tty_line(self, text: str, *, style: str) -> None:
        with self._lock:
            if self._can_print_tty():
                self._console.print(Text(text, style=style))

    def _emit_tool_line(self, text: str, *, style: str) -> None:
        with self._lock:
            if self._can_print_tty():
                if not self._turn_has_tool_output:
                    self._console.print()
                self._console.print(Text(text, style=style))
            self._turn_has_tool_output = True


class InteractiveRenderer:
    """Renderer for the basic interactive CLI loop."""

    def __init__(self, stream: OutputStream) -> None:
        self._console = build_console(stream)
        self._lock = Lock()
        self._turn_has_tool_output = False

    def __enter__(self) -> InteractiveRenderer:
        """Enter the renderer context."""
        self._turn_has_tool_output = False
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        """Exit the renderer context."""
        return

    def handle_event(self, event: str, payload: dict[str, object]) -> None:
        """Handle one agent runtime event."""
        parsed = parse_render_event(event, payload)
        if parsed is None:
            return
        match parsed:
            case ProviderWarningEvent(message=message):
                self._print_labeled_line("warn", message, style=PROVIDER_WARNING_STYLE)
            case CompactionStartEvent():
                self._print_labeled_line("compact", parsed.summary_text, style="yellow")
            case CompactionEndEvent():
                self._print_labeled_line(
                    "compact", parsed.format_line(), style="yellow"
                )
            case CompactionNoteEvent(note=note):
                print_scrollback_notice(self._console, note)
            case CommentaryEvent(text=text) if text is not None:
                self.print_commentary(text)
            case ToolStartEvent(preview=preview):
                if not self._turn_has_tool_output:
                    self._console.print()
                self._print_event_line(preview)
                self._turn_has_tool_output = True
            case ToolEndEvent(error=error) if error is not None:
                self._print_event_line(error)
                self._turn_has_tool_output = True
            case _:
                return

    def print_intro(self) -> None:
        """Print the basic input-mode intro banner."""
        print_version_banner(self._console)
        from yoke.cli.interactive.prompt.keys import shortcut_notice

        self._console.print(Text(shortcut_notice(basic=True) + "\n", style="dim"))

    def print_agent_output(self, text: str) -> None:
        """Print a complete assistant block."""
        with self._lock:
            if self._turn_has_tool_output:
                print_tool_response_divider(self._console)
                self._turn_has_tool_output = False
            print_rendered_agent_output(self._console, text)

    def print_commentary(self, text: str) -> None:
        """Print assistant commentary without labels or dividers."""
        with self._lock:
            print_scrollback_commentary(self._console, text)

    def print_error(self, message: str) -> None:
        """Print an error line."""
        self._print_labeled_line("error", message, style="red")

    def _print_labeled_line(self, label: str, text: str, *, style: str) -> None:
        with self._lock:
            self._console.print(Text(f"{label:>5} {text}", style=style))

    def _print_event_line(self, text: str, *, style: str = "dim") -> None:
        with self._lock:
            self._console.print(Text(text, style=style))
