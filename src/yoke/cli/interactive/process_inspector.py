"""Fullscreen prompt-toolkit inspector for live command processes."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from yoke.agent.tools.command_process.types import CommandProcessSnapshot
from yoke.cli.backend.daemon.inspection import DaemonInspection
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

PROCESS_INSPECTOR_MIN_REDRAW_INTERVAL = 0.1
PROCESS_SNAPSHOT_REFRESH_INTERVAL = 0.5

_ICONS = {"running": "…", "exited": "✓", "failed": "✗"}
_STYLES = {"exited": "ansigreen", "failed": "ansired"}


@dataclass(slots=True)
class DetailOutputCache:
    """Cache the expensive wrapping of one selected process output tail."""

    _key: tuple[int, int, datetime, int, int, bool, int] | None = None
    _lines: list[str] = field(default_factory=list)

    def lines(
        self,
        process: CommandProcessSnapshot,
        *,
        wrap: bool,
        width: int,
    ) -> list[str]:
        """Return cached output lines for an unchanged process snapshot."""
        key = (
            process.session_id,
            process.pid,
            process.started_at,
            process.original_output_bytes,
            process.retained_output_bytes,
            wrap,
            width,
        )
        if key != self._key:
            self._key = key
            self._lines = wrap_lines(
                (process.output_tail or "(no output)").splitlines(),
                wrap=wrap,
                width=width,
            )
        return self._lines


@dataclass(slots=True)
class ProcessInspectorState(TwoPaneState):
    """Mutable UI state for the process inspector."""

    processes: list[CommandProcessSnapshot] = field(default_factory=list)
    detail_output_cache: DetailOutputCache = field(default_factory=DetailOutputCache)

    def __post_init__(self) -> None:
        """Start with the newest retained process selected."""
        if self.processes:
            self.cursor.index = len(self.processes) - 1


class ProcessSnapshotCache:
    """Coalesce process notifications and cache decoded snapshots."""

    def __init__(
        self,
        manager: DaemonInspection,
        *,
        refresh_interval: float = PROCESS_SNAPSHOT_REFRESH_INTERVAL,
    ) -> None:
        self._manager = manager
        self._refresh_interval = refresh_interval
        self._dirty = threading.Event()
        self._processes = manager.snapshots()
        self._refreshed_at = time.monotonic()

    def mark_dirty(self) -> None:
        """Record that the manager has newer process state."""
        self._dirty.set()

    def snapshots(self) -> list[CommandProcessSnapshot]:
        """Refresh once per change batch or periodic elapsed-time tick."""
        now = time.monotonic()
        if (
            not self._dirty.is_set()
            and now - self._refreshed_at < self._refresh_interval
        ):
            return self._processes
        self._dirty.clear()
        self._processes = self._manager.snapshots()
        self._refreshed_at = now
        return self._processes


def render_view_html(
    state: ProcessInspectorState,
    processes: Sequence[CommandProcessSnapshot],
) -> str:
    """Render the complete process inspector as prompt-toolkit HTML."""
    return render_two_pane_html(_PROCESS_SPEC, state, processes)


def open_live_process_inspector(manager: DaemonInspection) -> None:
    """Open a fullscreen alternate-buffer view of command processes."""
    snapshot_cache = ProcessSnapshotCache(manager)
    state = ProcessInspectorState(processes=snapshot_cache.snapshots())

    def current_processes() -> list[CommandProcessSnapshot]:
        next_processes = snapshot_cache.snapshots()
        state.cursor.refresh(
            state.processes, next_processes, key=lambda process: process.session_id
        )
        state.processes = next_processes
        return state.processes

    def subscribe(invalidate: Callable[[], None]) -> Callable[[], None]:
        def process_changed() -> None:
            snapshot_cache.mark_dirty()
            invalidate()

        return manager.subscribe(process_changed)

    TwoPaneInspector(
        _PROCESS_SPEC,
        state,
        current_processes,
        subscribe=subscribe,
    ).run()


# ── Formatting & Spec Hooks ───────────────────────────────────────────────────


def _render_sidebar_row(
    process: CommandProcessSnapshot, index: int, width: int, state: TwoPaneState
) -> str:
    marker = ">" if index == state.cursor.index else " "
    command = " ".join(process.command.split())
    text = fit(
        f"{marker} {_ICONS[process.status]} {process.session_id} "
        f"{format_duration(process.elapsed_seconds)} {command}",
        width,
    )
    style = (
        "ansibrightblack"
        if state.active_pane != "sidebar"
        else _STYLES.get(process.status, "ansiyellow")
    )
    return f"<{style}>{escape_html(text)}</{style}>"


def _detail_metadata_lines(process: CommandProcessSnapshot) -> list[str]:
    exit_code = "-" if process.exit_code is None else str(process.exit_code)
    output_note = (
        f" (tail of {process.original_output_bytes:,} output bytes)"
        if process.original_output_bytes > process.retained_output_bytes
        else ""
    )
    return [
        f"Command session {process.session_id}",
        "",
        "PROCESS",
        f"status │ {process.status}",
        f"session ID │ {process.session_id}",
        f"OS PID │ {process.pid}",
        f"exit code │ {exit_code}",
        f"started │ {process.started_at.isoformat(timespec='seconds')}",
        f"elapsed │ {format_duration(process.elapsed_seconds)}",
        f"TTY │ {'yes' if process.tty else 'no'}",
        f"working directory │ {process.cwd}",
        "",
        "COMMAND",
        process.command,
        "",
        f"OUTPUT{output_note}",
    ]


def _render_detail_lines(
    process: CommandProcessSnapshot, width: int, state: TwoPaneState
) -> list[str]:
    metadata = wrap_lines(_detail_metadata_lines(process), wrap=state.wrap, width=width)
    if isinstance(state, ProcessInspectorState):
        output_lines = state.detail_output_cache.lines(
            process, wrap=state.wrap, width=width
        )
    else:
        output_lines = wrap_lines(
            (process.output_tail or "(no output)").splitlines(),
            wrap=state.wrap,
            width=width,
        )
    return [*metadata, *output_lines]


def _detail_copy_text(process: CommandProcessSnapshot, _state: TwoPaneState) -> str:
    return "\n".join(
        [*_detail_metadata_lines(process), process.output_tail or "(no output)"]
    )


def _footer_summary(
    state: TwoPaneState,
    processes: list[CommandProcessSnapshot],
    detail_line_count: int,
    body_rows: int,
) -> str:
    if state.notice:
        return state.notice
    if state.active_pane == "sidebar":
        running = sum(process.status == "running" for process in processes)
        return (
            f"PROCESSES focused · ↑/↓ move · → details · "
            f"{running} running · {len(processes)} retained"
        )
    start = min(detail_line_count, state.detail_scroll + 1)
    end = min(detail_line_count, state.detail_scroll + body_rows)
    return (
        f"DETAIL focused · ↑/↓ scroll · ← processes · {start}-{end}/{detail_line_count}"
    )


_PROCESS_SPEC: TwoPaneSpec[CommandProcessSnapshot] = TwoPaneSpec(
    title=(
        "Process Inspector - /ps  ←/→ panes  ↑/↓ move  "
        "g/G top/bottom  PgUp/PgDn page  w wrap  y copy  q close"
    ),
    sidebar_label="PROCESSES",
    empty_sidebar_text="No command processes yet.",
    empty_detail_text="No command processes have been started in this live runtime.",
    copy_notice="Copied selected process details to clipboard.",
    sidebar_width_bounds=(32, 48),
    render_sidebar_row=_render_sidebar_row,
    render_detail_lines=_render_detail_lines,
    detail_copy_text=_detail_copy_text,
    footer_summary=_footer_summary,
    min_redraw_interval=PROCESS_INSPECTOR_MIN_REDRAW_INTERVAL,
    refresh_interval=PROCESS_SNAPSHOT_REFRESH_INTERVAL,
)
