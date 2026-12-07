"""Prompt-toolkit renderers and toolbar helpers."""

from __future__ import annotations

from collections.abc import Callable

from yoke.agent.activity import activity_status_for_event
from yoke.cli.interactive.common import (
    format_context_usage_text,
    parse_context_usage_details,
)
from yoke.cli.interactive.toolbar import (
    format_bottom_toolbar as format_bottom_toolbar,
)
from yoke.cli.render.status import (
    CommentaryEvent,
    CompactionEndEvent,
    CompactionNoteEvent,
    CompactionStartEvent,
    ContextUsageEvent,
    ProviderWarningEvent,
    StatusOnlyEvent,
    ToolEndEvent,
    ToolStartEvent,
    parse_render_event,
)

_RECORDED_TOOL_EVENTS = frozenset(
    {"tool_execution_start", "tool_execution_output_delta", "tool_execution_end"}
)


class PromptToolkitLiveRenderer:
    """Renderer for prompt-toolkit interactive sessions."""

    def __init__(  # noqa: PLR0913 - keyword constructor that the prompt app and renderer tests build directly
        self,
        *,
        begin_tool_block: Callable[[], None],
        emit_tool: Callable[[str, bool], None],
        emit_agent: Callable[[str], None],
        emit_commentary: Callable[[str], None],
        emit_error: Callable[[str], None],
        emit_notice: Callable[[str], None],
        set_status: Callable[[str], None],
        emit_warning: Callable[[str], None] | None = None,
        emit_tool_response_divider: Callable[[], None] | None = None,
        set_context_usage: Callable[[str | None], None] | None = None,
        set_context_details: Callable[[dict[str, int | None]], None] | None = None,
        set_turn_tokens: Callable[[dict[str, int | None]], None] | None = None,
        increment_tool_count: Callable[[], None] | None = None,
        emit_turn_summary: Callable[[dict[str, object]], None] | None = None,
        record_tool_event: Callable[[str, dict[str, object]], None] | None = None,
    ) -> None:
        self._begin_tool_block = begin_tool_block
        self._emit_tool_response_divider = emit_tool_response_divider
        self._emit_tool = emit_tool
        self._emit_agent = emit_agent
        self._emit_commentary = emit_commentary
        self._emit_error = emit_error
        self._emit_notice = emit_notice
        self._emit_warning = emit_warning or emit_notice
        self._set_status = set_status
        self._set_context_usage = set_context_usage
        self._set_context_details = set_context_details
        self._set_turn_tokens = set_turn_tokens
        self._increment_tool_count = increment_tool_count or (lambda: None)
        self._emit_turn_summary = emit_turn_summary
        self._record_tool_event = record_tool_event
        self._tool_divider_emitted = False
        self._turn_has_tool_output = False
        self._turn_input_tokens: int | None = None
        self._turn_output_tokens: int | None = None
        self._turn_reasoning_tokens: int | None = None
        self._status_text = ""

    def emit_turn_summary(self, summary: dict[str, object]) -> None:
        """Forward a finished turn's summary when the host renders one."""
        if self._emit_turn_summary is not None:
            self._emit_turn_summary(summary)

    def __enter__(self) -> PromptToolkitLiveRenderer:
        """Enter the renderer context."""
        self._tool_divider_emitted = False
        self._turn_has_tool_output = False
        self._turn_input_tokens = None
        self._turn_output_tokens = None
        self._turn_reasoning_tokens = None
        self._set_status_text("Thinking")
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        """Exit the renderer context."""
        self._tool_divider_emitted = False
        self._set_status_text("")
        return

    def _ensure_tool_block(self) -> None:
        """Emit the tool-call divider once for the current turn."""
        if self._tool_divider_emitted:
            return
        self._begin_tool_block()
        self._tool_divider_emitted = True

    def handle_event(self, event: str, payload: dict[str, object]) -> None:
        """Handle one runtime event."""
        if event in _RECORDED_TOOL_EVENTS and self._record_tool_event is not None:
            self._record_tool_event(event, payload)
        parsed = parse_render_event(event, payload)
        if parsed is None:
            return
        match parsed:
            case ProviderWarningEvent(message=message, status=status):
                self._emit_warning(message)
                self._set_status_text(status)
                return
            case ContextUsageEvent(payload=usage_payload):
                self._handle_context_usage(usage_payload)
                return
            case CompactionStartEvent():
                self._ensure_tool_block()
                self._emit_tool_output(f"compact: {parsed.summary_text}", False)
            case CompactionEndEvent():
                self._emit_tool_output(parsed.format_line(compact=True), not parsed.ok)
            case CompactionNoteEvent(note=note):
                self._emit_notice(note)
            case StatusOnlyEvent():
                pass
            case CommentaryEvent(text=text):
                self._ensure_tool_block()
                if text is not None:
                    self._emit_commentary(text)
            case ToolStartEvent(preview=preview):
                self._ensure_tool_block()
                self._emit_tool_output(preview, False)
                self._increment_tool_count()
            case ToolEndEvent(error=error):
                if error is not None:
                    self._emit_tool_output(error, True)
        self._set_status_from_event(event, payload)

    def _handle_context_usage(self, payload: dict[str, object]) -> None:
        if self._set_context_usage is not None:
            self._set_context_usage(format_context_usage_text(payload))
        if self._set_context_details is not None:
            self._set_context_details(parse_context_usage_details(payload))
        self._capture_turn_tokens(payload)

    def _capture_turn_tokens(self, payload: dict[str, object]) -> None:
        """Extract per-turn token counts from a usage payload."""
        input_tokens = payload.get("input_tokens")
        output_tokens = payload.get("output_tokens")
        reasoning_tokens = payload.get("reasoning_tokens")
        if isinstance(input_tokens, int):
            self._turn_input_tokens = input_tokens
        if isinstance(output_tokens, int):
            self._turn_output_tokens = output_tokens
        if isinstance(reasoning_tokens, int):
            self._turn_reasoning_tokens = reasoning_tokens
        if self._set_turn_tokens is not None:
            self._set_turn_tokens(
                {
                    "input_tokens": self._turn_input_tokens,
                    "output_tokens": self._turn_output_tokens,
                    "reasoning_tokens": self._turn_reasoning_tokens,
                }
            )

    def print_agent_output(self, text: str) -> None:
        """Emit assistant output."""
        if self._turn_has_tool_output and self._emit_tool_response_divider is not None:
            self._emit_tool_response_divider()
        self._emit_agent(text)
        self._turn_has_tool_output = False

    def print_error(self, message: str) -> None:
        """Emit an error line."""
        self._emit_error(message)

    def _emit_tool_output(self, text: str, failed: bool) -> None:
        if not self._turn_has_tool_output:
            self._emit_tool("", False)
        self._emit_tool(text, failed)
        self._turn_has_tool_output = True

    def _set_status_text(self, text: str) -> None:
        self._status_text = text
        self._set_status(text)

    def _set_status_from_event(self, event: str, payload: dict[str, object]) -> None:
        status = activity_status_for_event(
            event,
            payload,
            current=self._status_text or "Thinking",
        )
        if status is not None:
            self._set_status_text(status)
