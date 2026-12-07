"""Generic two-pane fullscreen prompt-toolkit inspector shell."""

from __future__ import annotations

import textwrap
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from html import escape
from typing import TYPE_CHECKING, Literal, override

from yoke.cli.list_cursor import ListCursor
from yoke.cli.runtime.terminal_output_gate import (
    suppress_terminal_output_for_fullscreen,
    terminal_size,
)

if TYPE_CHECKING:
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
    from prompt_toolkit.mouse_events import MouseEvent

DETAIL_DIM_OPEN = '<style fg="#777777">'
DETAIL_DIM_CLOSE = "</style>"


@dataclass(slots=True, kw_only=True)
class TwoPaneState:
    """Shared mutable UI state for any two-pane inspector."""

    cursor: ListCursor = field(default_factory=ListCursor)
    detail_scroll: int = 0
    search: str = ""
    searching: bool = False
    raw: bool = False
    wrap: bool = True
    notice: str = ""
    active_pane: Literal["sidebar", "detail"] = "sidebar"


@dataclass(frozen=True, slots=True)
class TwoPaneSpec[T]:
    """Domain-specific rendering and behavior hooks for ``TwoPaneInspector``."""

    title: str
    sidebar_label: str
    empty_sidebar_text: str
    empty_detail_text: str
    copy_notice: str
    sidebar_width_bounds: tuple[int, int]
    render_sidebar_row: Callable[[T, int, int, TwoPaneState], str]
    render_detail_lines: Callable[[T, int, TwoPaneState], list[str]]
    detail_copy_text: Callable[[T, TwoPaneState], str]
    footer_summary: Callable[[TwoPaneState, list[T], int, int], str]
    detail_label: str = "DETAIL"
    supports_search: bool = False
    supports_raw: bool = False
    mouse_support: bool = False
    extra_quit_keys: tuple[str, ...] = ()
    min_redraw_interval: float = 0.05
    refresh_interval: float | None = None


def layout_metrics(
    width_bounds: tuple[int, int],
) -> tuple[int, int, int, int]:
    """Return ``(columns, body_rows, list_width, detail_width)``."""
    columns, rows = terminal_size()
    columns = max(60, columns)
    body_rows = max(4, rows - 5)
    min_w, max_w = width_bounds
    list_width = min(max(min_w, columns // 3), max_w)
    detail_width = max(20, columns - list_width - 3)
    return columns, body_rows, list_width, detail_width


def page_step() -> int:
    """Return detail page-scroll step."""
    return max(1, terminal_size()[1] - 8)


def move_selection[T](state: TwoPaneState, items: Sequence[T], delta: int) -> None:
    """Move sidebar selection and reset detail scroll."""
    if not items:
        return
    state.cursor.move(delta, len(items))
    state.detail_scroll = 0


def selected_item[T](state: TwoPaneState, items: Sequence[T]) -> T | None:
    """Clamp cursor and return the selected item, if any."""
    if not items:
        return None
    state.cursor.select(state.cursor.index, len(items))
    return items[state.cursor.index]


def render_two_pane_html[T](
    spec: TwoPaneSpec[T],
    state: TwoPaneState,
    items: Sequence[T],
) -> str:
    """Render a complete two-pane inspector view as prompt-toolkit HTML."""
    visible = list(items)
    columns, body_rows, list_width, detail_width = layout_metrics(
        spec.sidebar_width_bounds
    )
    selected = selected_item(state, visible)
    if not visible:
        left_lines = [spec.empty_sidebar_text]
    else:
        window = visible[state.cursor.viewport(len(visible), body_rows)]
        left_lines = [
            spec.render_sidebar_row(item, index, list_width, state)
            for index, item in enumerate(window, start=state.cursor.scroll)
        ]
    detail_lines = (
        spec.render_detail_lines(selected, detail_width, state)
        if selected is not None
        else [spec.empty_detail_text]
    )
    max_scroll = max(0, len(detail_lines) - body_rows)
    state.detail_scroll = max(0, min(state.detail_scroll, max_scroll))
    detail_window = detail_lines[state.detail_scroll : state.detail_scroll + body_rows]

    left_header = pane_label(
        spec.sidebar_label, list_width, active=state.active_pane == "sidebar"
    )
    right_header = pane_label(
        spec.detail_label, detail_width, active=state.active_pane == "detail"
    )
    footer = spec.footer_summary(state, visible, len(detail_lines), body_rows)
    lines = [
        escape_html(fit(spec.title, columns)),
        f"{left_header} │ {right_header}",
        "─" * columns,
    ]
    for index in range(body_rows):
        left = left_lines[index] if index < len(left_lines) else ""
        right = detail_window[index] if index < len(detail_window) else ""
        lines.append(
            f"{fit_cell(left, list_width, trusted_markup=bool(visible and index < len(left_lines)))} │ "
            f"{fit_cell(right, detail_width)}"
        )
    lines.append("─" * columns)
    lines.append(escape_html(fit(footer, columns)))
    return "\n".join(lines)


class TwoPaneInspector[T]:
    """Fullscreen two-pane prompt-toolkit inspector driven by a ``TwoPaneSpec``."""

    def __init__(
        self,
        spec: TwoPaneSpec[T],
        state: TwoPaneState,
        items_provider: Callable[[], list[T]],
        *,
        subscribe: Callable[[Callable[[], None]], Callable[[], None]] | None = None,
    ) -> None:
        self._spec = spec
        self._state = state
        self._items_provider = items_provider
        self._subscribe = subscribe

    def run(self) -> None:
        """Run the fullscreen alternate-buffer application until closed."""
        from prompt_toolkit.application import Application
        from prompt_toolkit.formatted_text import HTML
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import Layout
        from prompt_toolkit.layout.containers import Window
        from prompt_toolkit.layout.controls import FormattedTextControl

        key_bindings = KeyBindings()
        self.register_keys(key_bindings)

        def formatted_rows() -> HTML:
            return HTML(
                render_two_pane_html(self._spec, self._state, self._items_provider())
            )

        inspector = self

        class InspectorControl(FormattedTextControl):
            @override
            def mouse_handler(self, mouse_event: MouseEvent) -> None:
                if inspector._spec.mouse_support:
                    inspector._handle_mouse(mouse_event)
                    app.invalidate()
                return

        control = InspectorControl(formatted_rows, focusable=True)
        app: Application[None] = Application(
            layout=Layout(Window(content=control, always_hide_cursor=True)),
            key_bindings=key_bindings,
            full_screen=True,
            mouse_support=self._spec.mouse_support,
            min_redraw_interval=self._spec.min_redraw_interval,
            refresh_interval=self._spec.refresh_interval,
        )
        unsubscribe = (
            self._subscribe(app.invalidate) if self._subscribe is not None else None
        )
        with (
            suppress(EOFError, KeyboardInterrupt),
            suppress_terminal_output_for_fullscreen(),
        ):
            try:
                app.run()
            finally:
                if unsubscribe is not None:
                    unsubscribe()

    def register_keys(self, key_bindings: KeyBindings) -> None:
        """Register navigation, mode, search, copy, and exit bindings."""
        self._register_navigation_keys(key_bindings)
        self._register_mode_and_action_keys(key_bindings)
        if self._spec.supports_search:
            self._register_search_keys(key_bindings)

    def _step(self, delta: int) -> None:
        if self._state.active_pane == "sidebar":
            move_selection(self._state, self._items_provider(), delta)
        else:
            self._state.detail_scroll = max(0, self._state.detail_scroll + delta)

    def _register_navigation_keys(self, key_bindings: KeyBindings) -> None:
        from prompt_toolkit.keys import Keys

        state = self._state

        @key_bindings.add(Keys.Down)
        @key_bindings.add("j")
        @key_bindings.add(Keys.ScrollDown)
        def _down(event: KeyPressEvent) -> None:
            self._step(1)
            event.app.invalidate()

        @key_bindings.add(Keys.Up)
        @key_bindings.add("k")
        @key_bindings.add(Keys.ScrollUp)
        def _up(event: KeyPressEvent) -> None:
            self._step(-1)
            event.app.invalidate()

        @key_bindings.add("pagedown")
        def _page_down(event: KeyPressEvent) -> None:
            state.detail_scroll += page_step()
            event.app.invalidate()

        @key_bindings.add("pageup")
        def _page_up(event: KeyPressEvent) -> None:
            state.detail_scroll = max(0, state.detail_scroll - page_step())
            event.app.invalidate()

        @key_bindings.add("h")
        @key_bindings.add("l")
        def _toggle_pane(event: KeyPressEvent) -> None:
            state.active_pane = (
                "detail" if state.active_pane == "sidebar" else "sidebar"
            )
            event.app.invalidate()

        @key_bindings.add(Keys.Left)
        def _focus_sidebar(event: KeyPressEvent) -> None:
            state.active_pane = "sidebar"
            event.app.invalidate()

        @key_bindings.add(Keys.Right)
        def _focus_detail(event: KeyPressEvent) -> None:
            state.active_pane = "detail"
            event.app.invalidate()

        @key_bindings.add("home")
        @key_bindings.add("g")
        def _home(event: KeyPressEvent) -> None:
            if state.active_pane == "sidebar":
                state.cursor.index = 0
            state.detail_scroll = 0
            event.app.invalidate()

        @key_bindings.add("end")
        @key_bindings.add("G")
        def _end(event: KeyPressEvent) -> None:
            if state.active_pane == "sidebar":
                state.cursor.index = max(0, len(self._items_provider()) - 1)
                state.detail_scroll = 0
            else:
                state.detail_scroll = 10**9
            event.app.invalidate()

    def _register_mode_and_action_keys(self, key_bindings: KeyBindings) -> None:
        state = self._state
        spec = self._spec

        @key_bindings.add("w")
        def _toggle_wrap(event: KeyPressEvent) -> None:
            state.wrap = not state.wrap
            state.detail_scroll = 0
            event.app.invalidate()

        if spec.supports_raw:

            @key_bindings.add("r")
            def _toggle_raw(event: KeyPressEvent) -> None:
                state.raw = not state.raw
                state.detail_scroll = 0
                event.app.invalidate()

        @key_bindings.add("y")
        def _copy_selected(event: KeyPressEvent) -> None:
            from prompt_toolkit.clipboard import ClipboardData

            item = selected_item(state, self._items_provider())
            if item is None:
                return
            event.app.clipboard.set_data(
                ClipboardData(spec.detail_copy_text(item, state))
            )
            state.notice = spec.copy_notice
            event.app.invalidate()

        @key_bindings.add("escape")
        def _escape(event: KeyPressEvent) -> None:
            if state.searching:
                state.searching = False
                state.notice = ""
                event.app.invalidate()
                return
            event.app.exit()

        for quit_key in ("c-c", "q", *spec.extra_quit_keys):

            @key_bindings.add(quit_key)
            def _quit(event: KeyPressEvent) -> None:
                event.app.exit()

    def _register_search_keys(self, key_bindings: KeyBindings) -> None:
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.keys import Keys

        state = self._state
        is_searching = Condition(lambda: state.searching)

        @key_bindings.add("/")
        def _start_search(event: KeyPressEvent) -> None:
            state.searching = True
            state.notice = "Search: "
            event.app.invalidate()

        @key_bindings.add("backspace", filter=is_searching)
        def _search_backspace(event: KeyPressEvent) -> None:
            state.search = state.search[:-1]
            state.cursor.index = 0
            state.detail_scroll = 0
            event.app.invalidate()

        @key_bindings.add("enter", filter=is_searching)
        def _finish_search(event: KeyPressEvent) -> None:
            state.searching = False
            state.notice = ""
            event.app.invalidate()

        @key_bindings.add(Keys.Any, filter=is_searching)
        def _search_text(event: KeyPressEvent) -> None:
            state.search += event.key_sequence[0].data
            state.cursor.index = 0
            state.detail_scroll = 0
            event.app.invalidate()

    def _handle_mouse(self, mouse_event: MouseEvent) -> None:
        from prompt_toolkit.mouse_events import MouseEventType

        state = self._state
        _, body_rows, list_width, _ = layout_metrics(self._spec.sidebar_width_bounds)
        x = mouse_event.position.x
        y = mouse_event.position.y
        if x <= list_width:
            state.active_pane = "sidebar"
        elif x >= list_width + 3:
            state.active_pane = "detail"
        if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            self._step(3)
            return
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            self._step(-3)
            return
        if mouse_event.event_type != MouseEventType.MOUSE_UP:
            return
        row = y - 3
        visible = self._items_provider()
        if state.active_pane == "sidebar" and 0 <= row < body_rows:
            index = state.cursor.scroll + row
            if 0 <= index < len(visible):
                state.cursor.index = index
                state.detail_scroll = 0


# ── Shared formatting & HTML styling utilities ────────────────────────────────


def wrap_lines(lines: Sequence[str], *, wrap: bool, width: int) -> list[str]:
    """Wrap lines to terminal width when wrapping is enabled."""
    base = list(lines) or [""]
    if not wrap:
        return base
    wrapped: list[str] = []
    target = max(1, width)
    for line in base:
        wrapped.extend(
            textwrap.wrap(
                line,
                width=target,
                replace_whitespace=False,
                drop_whitespace=False,
            )
            or [""]
        )
    return wrapped


def format_duration(duration: float | None) -> str:
    """Format a duration in seconds for compact display."""
    if duration is None:
        return ""
    return f"{duration:.1f}s" if duration < 10 else f"{duration:.0f}s"


def fit(text: str, width: int) -> str:
    """Pad or truncate text to a fixed terminal cell width."""
    if len(text) <= width:
        return text.ljust(width)
    if width <= 1:
        return text[:width]
    return f"{text[: width - 1]}…"


def escape_html(text: str) -> str:
    """Escape text after replacing control/surrogate characters."""
    return escape("".join(_xml_safe_character(char) for char in text))


def _xml_safe_character(char: str) -> str:
    value = ord(char)
    if value <= 0x1F:
        return chr(0x2400 + value)
    if value == 0x7F:
        return "␡"
    if 0x80 <= value <= 0x9F:
        return f"\\x{value:02x}"
    if (
        0x20 <= value <= 0xD7FF
        or 0xE000 <= value <= 0xFFFD
        or 0x10000 <= value <= 0x10FFFF
    ):
        return char
    return "\N{REPLACEMENT CHARACTER}"


def pane_label(label: str, width: int, *, active: bool) -> str:
    """Return a styled pane header label."""
    padded = fit(f" {label} ", width)
    if active:
        return f"<reverse><ansicyan>{escape_html(padded)}</ansicyan></reverse>"
    return f"<ansibrightblack>{escape_html(padded)}</ansibrightblack>"


def fit_cell(text: str, width: int, *, trusted_markup: bool = False) -> str:
    """Fit and style one cell for prompt-toolkit HTML."""
    if trusted_markup and text:
        return text
    return _style_detail_line(fit(text, width))


def _style_detail_line(text: str) -> str:
    body = text.rstrip(" ")
    padding = text[len(body) :]
    if body.startswith("╭─"):
        return f"<ansicyan>{escape_html(body)}</ansicyan>{padding}"
    if body.startswith(("[STDERR]", "[ERROR]")):
        return f"<ansired><b>{escape_html(body)}</b></ansired>{padding}"
    if body.startswith(("[STDOUT]", "[CONTENT]")):
        return f"<ansigreen><b>{escape_html(body)}</b></ansigreen>{padding}"
    if body.startswith("[META]"):
        return f"{DETAIL_DIM_OPEN}<b>{escape_html(body)}</b>{DETAIL_DIM_CLOSE}{padding}"
    prefix, sep, value = body.partition("│")
    if sep and prefix.strip().isdigit():
        rest = value.removeprefix(" ")
        return (
            f"{DETAIL_DIM_OPEN}{escape_html(prefix)} │{DETAIL_DIM_CLOSE} "
            f"{_style_status_symbols(rest, '')}{padding}"
        )
    if " │" in body:
        key, _, rest = body.partition(" │")
        return (
            f"<ansicyan>{escape_html(key.rstrip())}</ansicyan>"
            f"{DETAIL_DIM_OPEN} │{DETAIL_DIM_CLOSE}"
            f"{escape_html(rest)}{padding}"
        )
    if body.startswith(('"', "{", "}", "[", "]")):
        return f"{DETAIL_DIM_OPEN}{escape_html(body)}{DETAIL_DIM_CLOSE}{padding}"
    return _style_status_symbols(body, padding)


def _style_status_symbols(body: str, padding: str) -> str:
    styled = (
        escape_html(body)
        .replace("✓", "<ansigreen>✓</ansigreen>")
        .replace("✗", "<ansired>✗</ansired>")
        .replace("…", "<ansiyellow>…</ansiyellow>")
    )
    return f"{styled}{padding}"
