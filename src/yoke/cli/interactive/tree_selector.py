"""Prompt-toolkit session tree selector."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from prompt_toolkit.formatted_text.base import StyleAndTextTuples

from yoke.agent.models import ConversationEntry
from yoke.cli.list_cursor import ListCursor
from yoke.cli.render import truncate_cli_text
from yoke.cli.runtime.selector.ui import selector_page_step, selector_terminal_size
from yoke.cli.runtime.terminal_output_gate import (
    suppress_terminal_output_for_fullscreen,
)
from yoke.cli.runtime.tree_view import (
    TreeFilterMode,
    TreeNode,
    TreeRow,
    default_folded_tree_ids,
    flatten_tree_rows,
)

if TYPE_CHECKING:
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent

FILTER_MODES: tuple[TreeFilterMode, ...] = (
    "default",
    "no-tools",
    "user-only",
    "labeled-only",
    "all",
)

KIND_STYLES: dict[str, str] = {
    "instruction": "ansibrightblack bold",
    "user": "ansigreen bold",
    "assistant": "ansiblue bold",
    "assistant_tool_calls": "ansimagenta bold",
    "tool_result": "ansicyan bold",
    "tool_context": "ansibrightblack bold",
    "control": "ansiyellow bold",
    "memory_snapshot": "ansibrightmagenta bold",
    "skill_event": "ansibrightcyan bold",
    "compaction_summary": "ansibrightyellow bold",
    "branch_summary": "ansibrightblue bold",
}


@dataclass(slots=True)
class TreeSelectorResult:
    """Result returned by the tree selector."""

    action: str
    entry_id: str | None = None


def select_tree_entry_interactive(
    roots: Sequence[TreeNode],
    *,
    current_leaf_id: str | None,
    initial_selected_id: str | None = None,
) -> TreeSelectorResult | None:
    """Open a keyboard-driven tree selector."""
    return _TreeSelector(
        roots,
        current_leaf_id=current_leaf_id,
        initial_selected_id=initial_selected_id,
    ).run()


type _KeyHandler = Callable[[KeyPressEvent], None]


class _TreeSelector:
    """Own the cursor, filter, search, and fold state of one tree selector."""

    def __init__(
        self,
        roots: Sequence[TreeNode],
        *,
        current_leaf_id: str | None,
        initial_selected_id: str | None,
    ) -> None:
        self._roots = roots
        self._current_leaf_id = current_leaf_id
        self._initial_selected_id = initial_selected_id
        self._cursor = ListCursor()
        self._search = ""
        self._filter_mode: TreeFilterMode = "default"
        self._folded_ids = default_folded_tree_ids(roots)
        self._rows: list[TreeRow] = []
        self._rebuild_rows()

    def run(self) -> TreeSelectorResult | None:
        """Run the fullscreen selector and return the chosen action."""
        from prompt_toolkit.application import Application
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import Layout
        from prompt_toolkit.layout.containers import Window
        from prompt_toolkit.layout.controls import FormattedTextControl

        key_bindings = KeyBindings()
        self._bind(key_bindings)
        control = FormattedTextControl(self._formatted_rows, focusable=True)
        app: Application[TreeSelectorResult | None] = Application(
            layout=Layout(
                Window(
                    content=control,
                    always_hide_cursor=True,
                    wrap_lines=False,
                )
            ),
            key_bindings=key_bindings,
            full_screen=True,
            mouse_support=False,
        )
        with (
            suppress(EOFError, KeyboardInterrupt),
            suppress_terminal_output_for_fullscreen(),
        ):
            return app.run()
        return None

    def _rebuild_rows(self) -> None:
        cursor = self._cursor
        self._rows = rows = flatten_tree_rows(
            list(self._roots),
            current_leaf_id=self._current_leaf_id,
            filter_mode=self._filter_mode,
            search=self._search,
            folded_ids=set() if self._search else self._folded_ids,
        )
        if not rows:
            cursor.index = 0
            return
        wanted_id = self._initial_selected_id or self._current_leaf_id
        if wanted_id and cursor.index == 0:
            for index, row in enumerate(rows):
                if row.entry.id == wanted_id:
                    cursor.index = index
                    break
        cursor.select(cursor.index, len(rows))

    def _formatted_rows(self) -> StyleAndTextTuples:
        cursor = self._cursor
        rows = self._rows
        terminal_columns, terminal_rows = selector_terminal_size()
        body_rows = max(4, terminal_rows - 5)
        visible = rows[cursor.viewport(len(rows), body_rows)]
        title = "Session Tree"
        subtitle = (
            f"filter={self._filter_mode} search={self._search or '∅'}  "
            "enter select · f filter · l label · space fold · esc cancel"
        )
        fragments: StyleAndTextTuples = []

        def append_line(
            text: str | None = None,
            style: str = "",
            *,
            line_fragments: StyleAndTextTuples | None = None,
        ) -> None:
            if line_fragments is not None:
                fragments.extend(line_fragments)
            elif text is not None:
                fragments.append((style, text))
            fragments.append(("", "\n"))

        append_line(title)
        append_line(subtitle)
        append_line("")
        for index, row in enumerate(visible, start=cursor.scroll):
            line = _format_row(row, terminal_columns)
            if index == cursor.index:
                append_line(
                    line_fragments=_reverse_fragments(
                        line,
                        terminal_columns,
                    )
                )
            else:
                append_line(line_fragments=line)
        if not visible:
            append_line("No matching entries")
        append_line("")
        footer = f"{cursor.scroll + len(visible)}/{len(rows)} entries"
        fragments.append(("", footer))
        return fragments

    def _bind(self, key_bindings: KeyBindings) -> None:
        """Register every tree selector key in its established order."""
        from prompt_toolkit.keys import Keys

        handlers: tuple[tuple[tuple[str, ...], _KeyHandler], ...] = (
            (("j", "down"), self._down),
            (("k", "up"), self._up),
            (("pagedown",), self._page_down),
            (("pageup",), self._page_up),
            (("home",), self._home),
            (("end",), self._end),
            (("enter",), self._accept),
            (("l",), self._label),
            ((" ",), self._fold),
            (("f",), self._filter),
            (("c-h", "backspace"), self._backspace),
            (("escape", "c-c"), self._cancel),
            ((Keys.Any,), self._search_text),
        )
        for keys, handler in handlers:
            for key in keys:
                key_bindings.add(key)(handler)

    def _down(self, event: KeyPressEvent) -> None:
        if self._rows:
            self._cursor.move(1, len(self._rows))
        event.app.invalidate()

    def _up(self, event: KeyPressEvent) -> None:
        self._cursor.move(-1, len(self._rows))
        event.app.invalidate()

    def _page_down(self, event: KeyPressEvent) -> None:
        if self._rows:
            self._cursor.move(selector_page_step(), len(self._rows))
        event.app.invalidate()

    def _page_up(self, event: KeyPressEvent) -> None:
        self._cursor.move(-selector_page_step(), len(self._rows))
        event.app.invalidate()

    def _home(self, event: KeyPressEvent) -> None:
        self._cursor.index = 0
        event.app.invalidate()

    def _end(self, event: KeyPressEvent) -> None:
        if self._rows:
            self._cursor.end(len(self._rows))
        event.app.invalidate()

    def _accept(self, event: KeyPressEvent) -> None:
        if self._rows:
            event.app.exit(
                result=TreeSelectorResult(
                    "select",
                    self._rows[self._cursor.index].entry.id,
                )
            )

    def _label(self, event: KeyPressEvent) -> None:
        if self._rows:
            event.app.exit(
                result=TreeSelectorResult(
                    "label",
                    self._rows[self._cursor.index].entry.id,
                )
            )

    def _fold(self, event: KeyPressEvent) -> None:
        if self._rows:
            entry_id = self._rows[self._cursor.index].entry.id
            if entry_id in self._folded_ids:
                self._folded_ids.remove(entry_id)
            else:
                self._folded_ids.add(entry_id)
            self._rebuild_rows()
        event.app.invalidate()

    def _filter(self, event: KeyPressEvent) -> None:
        index = FILTER_MODES.index(self._filter_mode)
        self._filter_mode = FILTER_MODES[(index + 1) % len(FILTER_MODES)]
        self._cursor.index = 0
        self._rebuild_rows()
        event.app.invalidate()

    def _backspace(self, event: KeyPressEvent) -> None:
        self._search = self._search[:-1]
        self._cursor.index = 0
        self._rebuild_rows()
        event.app.invalidate()

    def _cancel(self, event: KeyPressEvent) -> None:
        event.app.exit(result=None)

    def _search_text(self, event: KeyPressEvent) -> None:
        data = event.data
        if data and data.isprintable():
            self._search += data
            self._cursor.index = 0
            self._rebuild_rows()
            event.app.invalidate()


def prompt_tree_label(default: str | None = None) -> str | None:
    """Prompt for a tree label."""
    from prompt_toolkit import prompt

    with suppress(EOFError, KeyboardInterrupt):
        return prompt("Label (empty clears): ", default=default or "")
    return None


def _format_row(
    row: TreeRow,
    terminal_columns: int,
) -> StyleAndTextTuples:
    folded = "+ " if row.folded else ""
    label = f" [{row.label}]" if row.label else ""
    text = _entry_text(row.entry)
    prefix = _format_branch_prefix(row.graph_prefix or "")
    marker = [("ansiyellow", "● ")] if row.current else []
    kind_style = KIND_STYLES.get(row.entry.kind, "bold")
    return _truncate_fragments(
        [
            *prefix,
            *marker,
            ("", folded),
            (kind_style, row.entry.kind),
            ("ansibrightblack", label),
            ("", f": {text}"),
        ],
        max(20, terminal_columns - 1),
    )


def _format_branch_prefix(prefix: str) -> StyleAndTextTuples:
    if not prefix:
        return []
    return [("", prefix)]


def _truncate_fragments(
    fragments: StyleAndTextTuples,
    width: int,
) -> StyleAndTextTuples:
    plain_text = "".join(text for _, text, *_ in fragments)
    truncated = truncate_cli_text(plain_text, width)
    remaining = len(truncated)
    if remaining <= 0:
        return []
    output: StyleAndTextTuples = []
    for fragment in fragments:
        style = fragment[0]
        text = fragment[1]
        if remaining <= 0:
            break
        piece = text[:remaining]
        remaining -= len(piece)
        output.append((style, piece))
    return output


def _reverse_fragments(
    fragments: StyleAndTextTuples,
    terminal_columns: int,
) -> StyleAndTextTuples:
    reversed_fragments: StyleAndTextTuples = []
    line_width = 0
    for fragment in fragments:
        style = fragment[0]
        combined_style = f"{style} reverse".strip()
        reversed_fragments.append((combined_style, fragment[1]))
        line_width += len(fragment[1])
    padding = max(0, terminal_columns - line_width)
    if padding:
        reversed_fragments.append(("reverse", " " * max(0, padding - 1)))
    return reversed_fragments


def _entry_text(entry: ConversationEntry) -> str:
    if entry.message is not None:
        return _single_line_preview(entry.message.display_text_content() or "")
    summary = entry.metadata.get("summary")
    return _single_line_preview(summary) if isinstance(summary, str) else ""


def _single_line_preview(text: str) -> str:
    return " ".join(text.split())
