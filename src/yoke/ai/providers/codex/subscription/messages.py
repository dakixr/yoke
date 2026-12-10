"""Codex Responses message/tool adapters backed by shared Responses conversion."""

from __future__ import annotations

from yoke.agent.models import Message
from yoke.ai.providers.codex.response_state import typed_assistant_message
from yoke.ai.providers.responses.messages import (
    codex_request_messages as codex_request_messages,
)
from yoke.ai.providers.responses.messages import (
    convert_responses_messages,
    convert_responses_text_message,
)
from yoke.ai.providers.responses.messages import (
    convert_responses_tools as convert_tools,
)
from yoke.ai.providers.responses.messages import (
    count_message_images as count_message_images,
)
from yoke.ai.providers.responses.messages import (
    responses_message_item as message_item,
)

__all__ = [
    "codex_request_messages",
    "convert_messages",
    "convert_text_message",
    "convert_tools",
    "count_message_images",
    "message_item",
]


def convert_messages(
    messages: list[Message],
) -> tuple[str, list[dict[str, object]]]:
    """Convert canonical messages to Codex Responses (instructions, input_items)."""
    instructions, items = convert_responses_messages(
        messages,
        codex_repair=True,
        inline_later_system=True,
        include_image_detail=False,
    )
    return instructions, [typed_assistant_message(item) for item in items]


def convert_text_message(message: Message) -> dict[str, object]:
    """Convert one message to a Codex Responses input item without image detail."""
    return convert_responses_text_message(message, include_image_detail=False)
