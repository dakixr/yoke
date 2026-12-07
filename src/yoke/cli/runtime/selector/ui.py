"""Unified interactive list, table, and multi-select selector UIs."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from html import escape
from typing import IO, TYPE_CHECKING, cast

from yoke.cli.list_cursor import ListCursor
from yoke.cli.runtime.selector.format import (
    GenericSelectorView,
    format_selector_table_header,
    format_selector_table_separator,
    generic_selector_footer,
    normalize_selector_scroll_offset,
    render_selector_html,
    truncate_selector_line,
)
from yoke.cli.runtime.selector.format import (
    SelectorTableColumns as SelectorTableColumns,
)
from yoke.cli.runtime.terminal_output_gate import (
    suppress_terminal_output_for_fullscreen,
)
from yoke.cli.runtime.terminal_output_gate import (
    terminal_size as selector_terminal_size,
)

if TYPE_CHECKING:
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent


def can_use_keyboard_selector(stream: IO[str] | None) -> bool:
    """Return whether the provided stream supports TTY keyboard selection.

    ``sys.stdout`` is ``None`` under ``pythonw``.
    """
    return stream is not None and stream.isatty()


def selector_page_step() -> int:
    """Return the number of rows advanced by page-up/page-down."""
    return max(1, selector_terminal_size()[1] - 6)


def _run_selector_app(
    render_html: Callable[[], str],
    key_bindings: KeyBindings,
    *,
    full_screen: bool,
) -> object:
    """Run one selector application and return its exit result."""
    from prompt_toolkit.application import Application
    from prompt_toolkit.formatted_text import HTML
    from prompt_toolkit.layout import Layout
    from prompt_toolkit.layout.containers import Window
    from prompt_toolkit.layout.controls import FormattedTextControl

    control = FormattedTextControl(lambda: HTML(render_html()), focusable=True)
    app: Application[object] = Application(
        layout=Layout(Window(content=control, always_hide_cursor=True)),
        key_bindings=key_bindings,
        full_screen=full_screen,
        mouse_support=False,
    )
    with (
        suppress(EOFError, KeyboardInterrupt),
        suppress_terminal_output_for_fullscreen(),
    ):
        return app.run()
    return None


def _bind_cursor_navigation(
    key_bindings: KeyBindings,
    cursor: ListCursor,
    count_fn: Callable[[], int],
    *,
    intercept_search_char: Callable[[str], bool] | None = None,
) -> None:
    @key_bindings.add("down")
    @key_bindings.add("j")
    def _down(event: KeyPressEvent) -> None:
        key = event.key_sequence[-1].key
        if intercept_search_char is not None and intercept_search_char(key):
            event.app.invalidate()
            return
        cursor.move(1, count_fn())
        event.app.invalidate()

    @key_bindings.add("up")
    @key_bindings.add("k")
    def _up(event: KeyPressEvent) -> None:
        key = event.key_sequence[-1].key
        if intercept_search_char is not None and intercept_search_char(key):
            event.app.invalidate()
            return
        cursor.move(-1, count_fn())
        event.app.invalidate()

    @key_bindings.add("pagedown")
    def _page_down(event: KeyPressEvent) -> None:
        cursor.move(selector_page_step(), count_fn())
        event.app.invalidate()

    @key_bindings.add("pageup")
    def _page_up(event: KeyPressEvent) -> None:
        cursor.move(-selector_page_step(), count_fn())
        event.app.invalidate()

    @key_bindings.add("home")
    def _home(event: KeyPressEvent) -> None:
        cursor.select(0, count_fn())
        event.app.invalidate()

    @key_bindings.add("end")
    def _end(event: KeyPressEvent) -> None:
        cursor.end(count_fn())
        event.app.invalidate()


def _bind_cancel_keys(key_bindings: KeyBindings) -> None:
    @key_bindings.add("c-c")
    @key_bindings.add("escape")
    @key_bindings.add("q")
    def _cancel(event: KeyPressEvent) -> None:
        event.app.exit(result=None)


def build_generic_selector_view[ItemT](
    items: Sequence[ItemT],
    *,
    selected_index: int,
    scroll_offset: int,
    terminal_columns: int,
    terminal_rows: int,
    title: str,
    subtitle: str | None,
    render_item: Callable[[ItemT, int, bool, int], str],
    footer: str,
) -> GenericSelectorView:
    """Build a rendered generic selector view."""
    columns = max(20, terminal_columns)
    subtitle_lines = subtitle.splitlines() if subtitle else []
    header_lines = 1 + len(subtitle_lines)
    body_rows = max(1, max(6, terminal_rows) - (header_lines + 3))
    selected_index = max(0, min(selected_index, len(items) - 1))
    scroll_offset = normalize_selector_scroll_offset(
        selected_index=selected_index,
        scroll_offset=scroll_offset,
        item_count=len(items),
        body_rows=body_rows,
    )
    visible_items = items[scroll_offset : scroll_offset + body_rows]
    lines = [truncate_selector_line(title, columns)]
    lines.extend(
        truncate_selector_line(line, columns, preserve_end=True)
        for line in subtitle_lines
    )
    lines.append("")
    lines.extend(
        truncate_selector_line(
            render_item(item, index, index == selected_index, columns),
            columns,
        )
        for index, item in enumerate(visible_items, start=scroll_offset)
    )
    lines.extend(
        [
            "",
            truncate_selector_line(
                generic_selector_footer(
                    scroll_offset=scroll_offset,
                    visible_count=len(visible_items),
                    item_count=len(items),
                    footer=footer,
                ),
                columns,
            ),
        ]
    )
    return GenericSelectorView(
        lines=lines,
        selected_line_index=header_lines + 1 + (selected_index - scroll_offset),
        scroll_offset=scroll_offset,
    )


def build_table_selector_view[ItemT](
    items: Sequence[ItemT],
    *,
    selected_index: int,
    scroll_offset: int,
    terminal_columns: int,
    terminal_rows: int,
    title: str,
    subtitle: str | None,
    columns: SelectorTableColumns,
    render_row: Callable[[ItemT, int, bool, SelectorTableColumns], str],
    footer: str,
) -> GenericSelectorView:
    """Build a rendered table selector view."""
    if columns.headers:
        header = (
            f"{format_selector_table_header(columns)}\n"
            f"{format_selector_table_separator(columns)}"
        )
        subtitle = f"{subtitle}\n{header}" if subtitle else header
    return build_generic_selector_view(
        items,
        selected_index=selected_index,
        scroll_offset=scroll_offset,
        terminal_columns=terminal_columns,
        terminal_rows=terminal_rows,
        title=title,
        subtitle=subtitle,
        render_item=lambda item, index, selected, _w: render_row(
            item, index, selected, columns
        ),
        footer=footer,
    )


def select_list_item_interactive[ItemT](
    items: Sequence[ItemT],
    *,
    title: str,
    subtitle: str | None = None,
    render_item: Callable[[ItemT, int, bool, int], str],
    footer: str,
) -> ItemT | None:
    """Render a keyboard-driven selector for an arbitrary list of items."""
    from prompt_toolkit.key_binding import KeyBindings

    if not items:
        return None
    cursor = ListCursor()

    def render_html() -> str:
        cols, rows = selector_terminal_size()
        view = build_generic_selector_view(
            items,
            selected_index=cursor.index,
            scroll_offset=cursor.scroll,
            terminal_columns=cols,
            terminal_rows=rows,
            title=title,
            subtitle=subtitle,
            render_item=render_item,
            footer=footer,
        )
        cursor.scroll = view.scroll_offset
        return render_selector_html(view)

    key_bindings = KeyBindings()
    _bind_cursor_navigation(key_bindings, cursor, lambda: len(items))
    _bind_cancel_keys(key_bindings)

    @key_bindings.add("enter")
    def _accept(event: KeyPressEvent) -> None:
        event.app.exit(result=items[cursor.index])

    return cast(
        "ItemT | None",
        _run_selector_app(render_html, key_bindings, full_screen=False),
    )


@dataclass(frozen=True, slots=True)
class TableSelectorOptions[ItemT]:
    """Optional search filter and single-key row action for a table selector."""

    filter_item: Callable[[ItemT, str], bool] | None = None
    filter_label: str = "Search"
    action_key: str | None = None
    action_label: str | None = None
    on_action: Callable[[ItemT], None] | None = None


@dataclass(slots=True)
class _TableState[ItemT]:
    items: Sequence[ItemT]
    filter_item: Callable[[ItemT, str], bool] | None
    filter_label: str
    footer: str
    subtitle: str | None
    action_key: str | None
    action_label: str | None
    on_action: Callable[[ItemT], None] | None
    cursor: ListCursor = field(default_factory=ListCursor)
    query: str = ""
    search_mode: bool = False

    def filtered(self) -> list[ItemT]:
        if self.filter_item is None or not self.query:
            return list(self.items)
        return [item for item in self.items if self.filter_item(item, self.query)]

    def visible_subtitle(self) -> str | None:
        if self.filter_item is None:
            return self.subtitle
        prompt = f"/{self.query}" if self.search_mode else self.query
        if not prompt:
            return self.subtitle
        status = f"{self.filter_label}: {prompt}"
        return f"{self.subtitle}\n{status}" if self.subtitle else status

    def current_footer(self) -> str:
        if self.search_mode:
            return "Type to search, Enter to keep filter, Esc to clear."
        footer = self.footer
        if self.action_key and self.action_label:
            footer = f"{footer}, {self.action_key} {self.action_label}"
        if self.filter_item is not None:
            footer = f"{footer}, / search"
        return footer

    def append_search(self, text: str) -> None:
        if text and not text.isspace():
            self.query += text
            self.cursor.index = self.cursor.scroll = 0

    def selected(self) -> ItemT | None:
        current = self.filtered()
        if not current:
            return None
        self.cursor.select(self.cursor.index, len(current))
        return current[self.cursor.index]


def _render_table_html[ItemT](
    state: _TableState[ItemT],
    *,
    title: str,
    columns: SelectorTableColumns,
    render_row: Callable[[ItemT, int, bool, SelectorTableColumns], str],
) -> str:
    terminal_columns, terminal_rows = selector_terminal_size()
    current = state.filtered()
    state.cursor.select(state.cursor.index, len(current))
    footer = state.current_footer()
    subtitle = state.visible_subtitle()
    if not current:
        width = max(20, terminal_columns)
        lines = [truncate_selector_line(title, width)]
        if subtitle:
            lines.extend(
                truncate_selector_line(line, width) for line in subtitle.splitlines()
            )
        if columns.headers:
            lines.append(format_selector_table_header(columns))
            lines.append(format_selector_table_separator(columns))
        lines.extend(
            ["", "No matching sessions.", "", truncate_selector_line(footer, width)]
        )
        return "\n".join(escape(line) for line in lines)
    view = build_table_selector_view(
        current,
        selected_index=state.cursor.index,
        scroll_offset=state.cursor.scroll,
        terminal_columns=terminal_columns,
        terminal_rows=terminal_rows,
        title=title,
        subtitle=subtitle,
        columns=columns,
        render_row=render_row,
        footer=footer,
    )
    state.cursor.scroll = view.scroll_offset
    return render_selector_html(view)


def _bind_table_keys[ItemT](
    key_bindings: KeyBindings, state: _TableState[ItemT]
) -> None:
    def intercept_search_char(key: str) -> bool:
        if not state.search_mode:
            return False
        if key in {"j", "k"}:
            state.append_search(key)
        return True

    _bind_cursor_navigation(
        key_bindings,
        state.cursor,
        lambda: len(state.filtered()),
        intercept_search_char=intercept_search_char,
    )
    _bind_table_search_keys(key_bindings, state)
    _bind_table_action_key(key_bindings, state)
    _bind_table_cancel_keys(key_bindings, state)


def _bind_table_search_keys[ItemT](
    key_bindings: KeyBindings, state: _TableState[ItemT]
) -> None:
    """Bind accepting a row and editing the search query."""
    from prompt_toolkit.keys import Keys

    @key_bindings.add("enter")
    def _accept(event: KeyPressEvent) -> None:
        if state.search_mode:
            state.search_mode = False
            event.app.invalidate()
            return
        if (item := state.selected()) is not None:
            event.app.exit(result=item)

    @key_bindings.add("/")
    def _start_search(event: KeyPressEvent) -> None:
        if state.filter_item is not None:
            state.search_mode = True
            event.app.invalidate()

    @key_bindings.add("backspace")
    def _backspace(event: KeyPressEvent) -> None:
        if state.search_mode:
            state.query = state.query[:-1]
            event.app.invalidate()

    @key_bindings.add(Keys.Any)
    def _search_any(event: KeyPressEvent) -> None:
        if state.search_mode and event.data and event.data.isprintable():
            state.append_search(event.data)
            event.app.invalidate()


def _bind_table_action_key[ItemT](
    key_bindings: KeyBindings, state: _TableState[ItemT]
) -> None:
    """Bind the optional single-key row action."""
    if not state.action_key or state.on_action is None:
        return
    action_key = state.action_key
    on_action = state.on_action

    @key_bindings.add(action_key)
    def _action(event: KeyPressEvent) -> None:
        if state.search_mode:
            state.append_search(action_key)
        elif (item := state.selected()) is not None:
            on_action(item)
        event.app.invalidate()


def _bind_table_cancel_keys[ItemT](
    key_bindings: KeyBindings, state: _TableState[ItemT]
) -> None:
    """Bind leaving search mode or closing the selector."""

    @key_bindings.add("c-c")
    @key_bindings.add("escape")
    @key_bindings.add("q")
    def _cancel(event: KeyPressEvent) -> None:
        key = event.key_sequence[-1].key
        if state.search_mode and key != "c-c":
            if key == "q":
                state.append_search("q")
            else:
                state.query = ""
                state.search_mode = False
            event.app.invalidate()
            return
        event.app.exit(result=None)


def select_table_item_interactive[ItemT](
    items: Sequence[ItemT],
    *,
    title: str,
    subtitle: str | None = None,
    columns: SelectorTableColumns,
    render_row: Callable[[ItemT, int, bool, SelectorTableColumns], str],
    footer: str,
    options: TableSelectorOptions[ItemT] | None = None,
) -> ItemT | None:
    """Render a keyboard-driven fullscreen selector for rows arranged as a table."""
    from prompt_toolkit.key_binding import KeyBindings

    if not items:
        return None
    extras = options or TableSelectorOptions()
    state = _TableState(
        items=items,
        filter_item=extras.filter_item,
        filter_label=extras.filter_label,
        footer=footer,
        subtitle=subtitle,
        action_key=extras.action_key,
        action_label=extras.action_label,
        on_action=extras.on_action,
    )
    key_bindings = KeyBindings()
    _bind_table_keys(key_bindings, state)
    return cast(
        "ItemT | None",
        _run_selector_app(
            lambda: _render_table_html(
                state, title=title, columns=columns, render_row=render_row
            ),
            key_bindings,
            full_screen=True,
        ),
    )


def select_table_items_interactive[ItemT](
    items: Sequence[ItemT],
    *,
    title: str,
    subtitle: str | None = None,
    columns: SelectorTableColumns,
    render_row: Callable[[ItemT, int, bool, bool, SelectorTableColumns], str],
    footer: str,
    selected_indexes: set[int] | None = None,
) -> set[int] | None:
    """Render a fullscreen multi-select table and return selected indexes."""
    from prompt_toolkit.key_binding import KeyBindings

    if not items:
        return set()
    cursor = ListCursor()
    active_indexes = set(selected_indexes or set())

    def render_html() -> str:
        cols, rows = selector_terminal_size()
        view = build_table_selector_view(
            items,
            selected_index=cursor.index,
            scroll_offset=cursor.scroll,
            terminal_columns=cols,
            terminal_rows=rows,
            title=title,
            subtitle=subtitle,
            columns=columns,
            render_row=lambda item, idx, is_cur, c: render_row(
                item, idx, is_cur, idx in active_indexes, c
            ),
            footer=footer,
        )
        cursor.scroll = view.scroll_offset
        return render_selector_html(view)

    key_bindings = KeyBindings()
    _bind_cursor_navigation(key_bindings, cursor, lambda: len(items))
    _bind_cancel_keys(key_bindings)

    @key_bindings.add(" ")
    def _toggle(event: KeyPressEvent) -> None:
        if cursor.index in active_indexes:
            active_indexes.remove(cursor.index)
        else:
            active_indexes.add(cursor.index)
        event.app.invalidate()

    @key_bindings.add("a")
    def _enable_all(event: KeyPressEvent) -> None:
        active_indexes.update(range(len(items)))
        event.app.invalidate()

    @key_bindings.add("d")
    def _disable_all(event: KeyPressEvent) -> None:
        active_indexes.clear()
        event.app.invalidate()

    @key_bindings.add("enter")
    def _accept(event: KeyPressEvent) -> None:
        event.app.exit(result=set(active_indexes))

    return cast(
        "set[int] | None",
        _run_selector_app(render_html, key_bindings, full_screen=True),
    )
