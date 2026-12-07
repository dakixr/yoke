"""Fullscreen prompt-toolkit inspector for tool call traces."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from yoke.agent.observability import (
    ToolTraceContext as ToolTraceContext,
)
from yoke.agent.observability import (
    ToolTraceEntry as ToolTraceEntry,
)
from yoke.agent.observability import (
    ToolTraceOutputChunk as ToolTraceOutputChunk,
)
from yoke.agent.observability import (
    ToolTraceStore as ToolTraceStore,
)
from yoke.agent.observability.tool_transcript import (
    entries_from_messages as entries_from_messages,
)
from yoke.agent.observability.tool_transcript import (
    merge_trace_entries as merge_trace_entries,
)
from yoke.cli.interactive.two_pane import (
    TwoPaneInspector,
    TwoPaneSpec,
    TwoPaneState,
    escape_html,
    fit,
    format_duration,
    render_two_pane_html,
    wrap_lines,
)
from yoke.cli.interactive.two_pane import (
    move_selection as move_selection,
)
from yoke.cli.render.base import format_tool_preview

type ToolInspectorItem = ToolTraceEntry | ToolTraceContext

_TEXT_KEYS = ("input", "stdout", "stderr", "output", "content", "error")
_ERROR_KEYS = ("stderr", "error")
_STATUS_ICONS = {"ok": "✓", "failed": "✗", "cancelled": "■", "running": "…"}
_STATUS_LABELS = {
    "ok": "success",
    "failed": "failed",
    "cancelled": "cancelled",
    "running": "running",
    "pending": "pending",
}
_SIDEBAR_STYLES = {
    "ok": "ansigreen",
    "failed": "ansired",
    "cancelled": "ansibrightblack",
}


@dataclass(slots=True)
class ToolInspectorState(TwoPaneState):
    """Mutable UI state for the tool inspector."""

    entries: list[ToolTraceEntry] = field(default_factory=list)
    data_revision: int = 0
    source_revision: object | None = None
    detail_cache_key: tuple[object, ...] | None = field(default=None, repr=False)
    detail_cache_lines: list[str] = field(default_factory=list, repr=False)

    def __post_init__(self) -> None:
        """Start on the newest sidebar item by default."""
        items = sidebar_items(self.entries)
        if items:
            self.cursor.index = len(items) - 1


def sidebar_items(entries: Sequence[ToolTraceEntry]) -> list[ToolInspectorItem]:
    """Return selectable sidebar items for tool entries and surrounding context."""
    items: list[ToolInspectorItem] = []
    for entry in entries:
        if entry.context:
            items.extend(entry.context)
        items.append(entry)
        if entry.after_context:
            items.extend(entry.after_context)
    return items


def render_view_html(
    state: ToolInspectorState,
    visible: Sequence[ToolInspectorItem],
) -> str:
    """Render the tool inspector view as prompt-toolkit HTML."""
    return render_two_pane_html(_TOOL_SPEC, state, visible)


def open_tool_inspector(entries: Sequence[ToolTraceEntry]) -> None:
    """Open a fullscreen alternate-buffer view of tool calls."""
    open_live_tool_inspector(lambda: list(entries), revision_provider=lambda: 0)


def open_live_tool_inspector(
    entries_provider: Callable[[], Sequence[ToolTraceEntry]],
    *,
    trace_store: ToolTraceStore | None = None,
    revision_provider: Callable[[], object] | None = None,
) -> None:
    """Open a fullscreen alternate-buffer view of live tool calls."""
    if revision_provider is None and trace_store is not None:
        revision_provider = trace_store.version
    initial_revision = revision_provider() if revision_provider is not None else None
    state = ToolInspectorState(
        entries=list(entries_provider()),
        source_revision=initial_revision,
    )
    visible_cache_key: tuple[int, str] | None = None
    visible_cache: list[ToolInspectorItem] = []
    search_index_revision = -1
    search_index: list[tuple[ToolInspectorItem, str]] = []

    def visible_entries() -> list[ToolInspectorItem]:
        nonlocal search_index, search_index_revision
        nonlocal visible_cache_key, visible_cache
        _refresh_entries(state, entries_provider, revision_provider)
        query = state.search.strip().lower()
        cache_key = (state.data_revision, query)
        if cache_key == visible_cache_key:
            return visible_cache
        items = sidebar_items(state.entries)
        if not query:
            visible_cache = items
        else:
            if search_index_revision != state.data_revision:
                search_index = [(item, _entry_text(item)) for item in items]
                search_index_revision = state.data_revision
            visible_cache = [item for item, text in search_index if query in text]
        visible_cache_key = cache_key
        return visible_cache

    subscribe = trace_store.subscribe if trace_store is not None else None
    TwoPaneInspector(
        _TOOL_SPEC,
        state,
        visible_entries,
        subscribe=subscribe,
    ).run()


# ── Formatting & Spec Hooks ───────────────────────────────────────────────────


def _render_sidebar_row(
    entry: ToolInspectorItem, index: int, width: int, state: TwoPaneState
) -> str:
    marker = ">" if index == state.cursor.index else " "
    if isinstance(entry, ToolTraceContext):
        label = "usr" if entry.role == "user" else "asst"
        text = fit(f"{marker} {label} {' '.join(entry.text.split())}", width)
        if state.active_pane != "sidebar":
            color = "ansibrightblack"
        else:
            color = "ansiblue" if entry.role == "assistant" else "ansiwhite"
        return f"<{color}>{escape_html(text)}</{color}>"
    icon = _STATUS_ICONS.get(entry.status, "?")
    duration = format_duration(entry.duration_seconds)
    summary = (
        format_tool_preview(entry.tool_name, entry.raw_arguments)
        .removeprefix(entry.tool_name)
        .strip()
        if entry.raw_arguments
        else ""
    )
    text = fit(f"{marker} {icon} {entry.tool_name} {duration} {summary}", width)
    color = (
        "ansibrightblack"
        if state.active_pane != "sidebar"
        else _SIDEBAR_STYLES.get(entry.status, "ansiyellow")
    )
    return f"<{color}>{escape_html(text)}</{color}>"


def _render_detail_lines(
    entry: ToolInspectorItem, width: int, state: TwoPaneState
) -> list[str]:
    if isinstance(state, ToolInspectorState):
        cache_key = (state.data_revision, id(entry), state.raw, state.wrap, width)
        if state.detail_cache_key == cache_key:
            return state.detail_cache_lines
        lines = wrap_lines(
            detail_text(entry, state).splitlines(), wrap=state.wrap, width=width
        )
        state.detail_cache_key = cache_key
        state.detail_cache_lines = lines
        return lines
    return wrap_lines(
        detail_text(entry, state).splitlines(), wrap=state.wrap, width=width
    )


def detail_text(entry: ToolInspectorItem, state: TwoPaneState) -> str:
    """Format one trace entry or context item as readable detail text."""
    if isinstance(entry, ToolTraceContext):
        if state.raw:
            return _pretty_json({"role": entry.role, "content": entry.text})
        heading = "User Message" if entry.role == "user" else "Assistant Message"
        return "\n".join(
            [heading, "", _section_header("Message"), entry.text or "(empty)"]
        )
    if state.raw:
        return _pretty_json(
            {
                "tool_call_id": entry.tool_call_id,
                "tool_name": entry.tool_name,
                "status": entry.status,
                "iteration": entry.iteration,
                "duration_seconds": entry.duration_seconds,
                "raw_arguments": entry.raw_arguments,
                "executed_arguments": entry.executed_arguments,
                "result": entry.result,
                "output_chunks": [
                    {"stream": c.stream, "text": c.text}
                    for c in entry.output_chunks or []
                ],
            }
        )
    metadata = [
        f"id: {entry.tool_call_id}",
        f"status: {_STATUS_LABELS.get(entry.status, entry.status)}",
    ]
    if entry.iteration is not None:
        metadata.append(f"iteration: {entry.iteration}")
    if entry.duration_seconds is not None:
        metadata.append(f"duration: {format_duration(entry.duration_seconds)}")
    parts = [
        f"{entry.tool_name}  {_STATUS_ICONS.get(entry.status, '?')}",
        " · ".join(metadata),
        "",
        _section_header("Arguments"),
        _format_arguments(entry.raw_arguments),
    ]
    if entry.executed_arguments is not None:
        parts.extend(
            [
                "",
                _section_header("Executed Arguments"),
                _pretty_json(entry.executed_arguments),
            ]
        )
    if entry.output_chunks:
        parts.extend(["", _section_header("Live Output"), _format_output_chunks(entry)])
    parts.extend(["", _section_header("Output"), _format_result(entry.result)])
    return "\n".join(parts)


def _footer_summary(
    state: TwoPaneState,
    visible: list[ToolInspectorItem],
    detail_line_count: int,
    body_rows: int,
) -> str:
    search = (
        f"Search: {state.search}_"
        if state.searching
        else (f"Search: {state.search}" if state.search else "")
    )
    if state.notice or search:
        return state.notice or search
    if state.active_pane == "sidebar":
        tool_count = sum(1 for item in visible if isinstance(item, ToolTraceEntry))
        return f"TOOLS focused · ↑/↓ move · → details · {tool_count} calls"
    start = min(detail_line_count, state.detail_scroll + 1)
    end = min(detail_line_count, state.detail_scroll + body_rows)
    return f"DETAIL focused · ↑/↓ scroll · ← tools · detail {start}-{end}/{detail_line_count}"


def _refresh_entries(
    state: ToolInspectorState,
    entries_provider: Callable[[], Sequence[ToolTraceEntry]],
    revision_provider: Callable[[], object] | None,
) -> None:
    next_revision = revision_provider() if revision_provider is not None else None
    if next_revision is not None and next_revision == state.source_revision:
        return
    current_items = sidebar_items(state.entries)
    next_entries = list(entries_provider())
    state.source_revision = next_revision
    if next_revision is None and next_entries == state.entries:
        return
    state.entries = next_entries
    state.data_revision += 1
    state.detail_cache_key = None
    state.detail_cache_lines.clear()
    state.cursor.refresh(current_items, sidebar_items(state.entries), key=_item_key)


def _item_key(item: ToolInspectorItem | None) -> tuple[str, str] | None:
    if item is None:
        return None
    if isinstance(item, ToolTraceContext):
        return ("context", f"{item.role}:{item.text}")
    return ("tool", item.tool_call_id)


def _entry_text(entry: ToolInspectorItem) -> str:
    if isinstance(entry, ToolTraceContext):
        return f"{entry.role} {entry.text}".lower()
    return " ".join(
        str(value).lower()
        for value in (
            entry.tool_name,
            entry.tool_call_id,
            entry.raw_arguments,
            entry.executed_arguments,
            entry.result,
            "".join(chunk.text for chunk in entry.output_chunks or []),
            entry.status,
            entry.context,
        )
        if value is not None
    )


def _pretty_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _section_header(title: str) -> str:
    return f"╭─ {title} " + "─" * max(2, 34 - len(title))


def _decode_escapes(text: str) -> str:
    return text.replace("\\r\\n", "\n").replace("\\n", "\n")


def _numbered_lines(text: str) -> str:
    lines = text.splitlines() or [""]
    width = len(str(len(lines)))
    return "\n".join(
        f"{index:>{width}} │ {line}" for index, line in enumerate(lines, 1)
    )


def _format_arguments(raw_arguments: str | None) -> str:
    if not raw_arguments:
        return "(empty)"
    try:
        parsed = json.loads(raw_arguments)
    except json.JSONDecodeError:
        return raw_arguments
    if not isinstance(parsed, dict):
        return _pretty_json(parsed)
    width = min(max((len(key) for key in parsed), default=0), 24)
    sections = [_format_arg_value(k, v, width) for k, v in parsed.items()]
    return "\n\n".join(sections) if sections else "(empty)"


def _format_arg_value(key: str, value: object, width: int) -> str:
    clipped = f"{key[:23]}…" if len(key) > 24 else key
    label = f"{clipped:<{width}} │"
    if isinstance(value, str):
        decoded = _decode_escapes(value)
        return (
            f"{label}\n{_numbered_lines(decoded)}"
            if "\n" in decoded
            else f"{label} {decoded}"
        )
    if isinstance(value, bool | int | float) or value is None:
        return f"{label} {value}"
    return f"{label}\n{_pretty_json(value)}"


def _format_result(result: dict[str, object] | None) -> str:
    if result is None:
        return "(pending)"
    keys = [key for key in _TEXT_KEYS if key in result]
    ordered = [k for k in _ERROR_KEYS if k in keys] + [
        k for k in keys if k not in _ERROR_KEYS
    ]
    blocks = [
        f"[{key.upper()}]\n{_numbered_lines(_decode_escapes(value))}"
        for key in ordered
        if isinstance(value := result.get(key), str) and value
    ]
    remaining = {k: v for k, v in result.items() if k not in _TEXT_KEYS}
    if remaining:
        blocks.append(f"[META]\n{_pretty_json(remaining)}")
    return "\n\n".join(blocks) if blocks else _pretty_json(result)


def _format_output_chunks(entry: ToolTraceEntry) -> str:
    lines = [
        f"{f'[{chunk.stream}] ' if chunk.stream else ''}{text}"
        for chunk in entry.output_chunks or []
        if (text := chunk.text.rstrip("\n"))
    ]
    return "\n".join(lines) or "(empty)"


_TOOL_SPEC: TwoPaneSpec[ToolInspectorItem] = TwoPaneSpec(
    title=(
        "Tool Inspector - Ctrl+O  "
        "←/→ panes  ↑/↓ move  g/G top/bottom  PgUp/PgDn page  "
        "/ search  r raw  w wrap  y copy  q close"
    ),
    sidebar_label="TOOLS",
    empty_sidebar_text="No tool calls yet.",
    empty_detail_text="No tool calls match the current search.",
    copy_notice="Copied selected tool details to clipboard.",
    sidebar_width_bounds=(28, 46),
    render_sidebar_row=_render_sidebar_row,
    render_detail_lines=_render_detail_lines,
    detail_copy_text=detail_text,
    footer_summary=_footer_summary,
    supports_search=True,
    supports_raw=True,
    mouse_support=True,
    extra_quit_keys=("c-o",),
    min_redraw_interval=0.05,
)
