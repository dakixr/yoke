"""Install the custom completion menu in a prompt-toolkit session."""

from __future__ import annotations

from typing import TYPE_CHECKING

from yoke.cli.interactive.completion.menu import YokeCompletionsMenu

if TYPE_CHECKING:
    from prompt_toolkit import PromptSession


def configure_prompt_session_completion_menu(
    prompt_session: PromptSession[str],
) -> None:
    """Replace prompt-toolkit's default popup with yoke's completion menu."""
    from prompt_toolkit.filters import has_focus
    from prompt_toolkit.layout.containers import (
        ConditionalContainer,
        Float,
        FloatContainer,
    )
    from prompt_toolkit.layout.controls import BufferControl

    try:
        default_buffer_window = prompt_session.layout.current_window
        buffer_control = default_buffer_window.content
        if isinstance(buffer_control, BufferControl):
            buffer_control.menu_position = lambda: 0
        completion_filter = has_focus(prompt_session.default_buffer)
        prompt_wrapper = prompt_session.layout.container.get_children()[0]
        if not isinstance(prompt_wrapper, ConditionalContainer):
            return
        float_container = prompt_wrapper.alternative_content
        if not isinstance(float_container, FloatContainer):
            return
        float_container.floats[:2] = [
            Float(
                xcursor=True,
                ycursor=True,
                transparent=True,
                content=YokeCompletionsMenu(
                    max_height=6,
                    extra_filter=completion_filter,
                ),
            )
        ]
        # The default buffer window already sizes itself through the prompt
        # session's own height callback, so the menu reserves its rows there.
    except (AttributeError, IndexError, TypeError):
        return
