"""Shared OpenAI Responses API message and tool conversion."""

from __future__ import annotations

from yoke.agent.models import Message
from yoke.ai.providers.openai_compat import (
    normalize_openai_request_messages,
    serialize_message_for_openai,
)


def convert_responses_messages(
    messages: list[Message],
    *,
    codex_repair: bool = False,
    inline_later_system: bool = False,
    include_image_detail: bool = True,
) -> tuple[str, list[dict[str, object]]]:
    """Convert canonical messages into Responses (instructions, input_items)."""
    normalized = (
        codex_request_messages(messages)
        if codex_repair
        else normalize_openai_request_messages(messages)
    )
    instructions: list[str] = []
    items: list[dict[str, object]] = []
    for message in normalized:
        if message.role == "system":
            text = message.text_content()
            if not text:
                continue
            # Only leading system context stays in instructions when callers
            # preserve cached prompt prefixes across mid-session skill activation.
            if inline_later_system and items:
                items.append(responses_message_item("developer", text))
            else:
                instructions.append(text)
            continue
        if message.role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": message.tool_call_id or "",
                    "output": message.text_content() or "",
                }
            )
            continue
        if message.role == "assistant" and message.tool_calls:
            if text := message.text_content():
                items.append(responses_message_item("assistant", text))
            items.extend(
                {
                    "type": "function_call",
                    "call_id": tool_call.id,
                    "name": tool_call.function.name,
                    "arguments": tool_call.function.arguments,
                }
                for tool_call in message.tool_calls
            )
            continue
        items.append(
            convert_responses_text_message(
                message, include_image_detail=include_image_detail
            )
        )
    return "\n\n".join(instructions), items


def codex_request_messages(messages: list[Message]) -> list[Message]:
    """Drop orphaned tool outputs and incomplete tool-call turns for Codex."""
    repaired: list[Message] = []
    pending_index: int | None = None
    pending_ids: list[str] = []
    buffered: list[Message] = []

    def drop_pending() -> None:
        nonlocal pending_index, pending_ids, buffered
        if pending_index is not None:
            del repaired[pending_index:]
            repaired.extend(
                msg.model_copy(deep=True) for msg in buffered if msg.role != "tool"
            )
        pending_index = None
        pending_ids = []
        buffered = []

    for message in messages:
        copied = message.model_copy(deep=True)
        if copied.role == "tool" and copied.tool_calls:
            copied.tool_calls = []
        if copied.role == "assistant" and copied.tool_calls:
            drop_pending()
            pending_index = len(repaired)
            pending_ids = [tool_call.id for tool_call in copied.tool_calls]
            repaired.append(copied)
        elif pending_index is not None:
            if (
                copied.role == "tool"
                and pending_ids
                and copied.tool_call_id == pending_ids[0]
            ):
                repaired.append(copied)
                pending_ids.pop(0)
                if not pending_ids:
                    pending_index = None
                    buffered = []
            else:
                buffered.append(copied)
        elif copied.role != "tool":
            repaired.append(copied)
    drop_pending()
    return repaired


def convert_responses_text_message(
    message: Message, *, include_image_detail: bool = True
) -> dict[str, object]:
    """Convert one user/assistant/developer message to a Responses input item."""
    serialized = serialize_message_for_openai(message)
    content = serialized.get("content", "")
    if not isinstance(content, list):
        return responses_message_item(message.role, str(content or ""))
    parts: list[dict[str, object]] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        part_type = part.get("type")
        if part_type == "text":
            parts.append({"type": "input_text", "text": part.get("text", "")})
        elif part_type == "image_url":
            parts.append(
                _image_part(part.get("image_url"), include_detail=include_image_detail)
            )
    return {"role": message.role, "content": parts}


def _image_part(image_url: object, *, include_detail: bool) -> dict[str, object]:
    url = image_url.get("url", "") if isinstance(image_url, dict) else ""
    detail = image_url.get("detail") if isinstance(image_url, dict) else None
    part: dict[str, object] = {"type": "input_image", "image_url": url}
    if include_detail and detail:
        part["detail"] = detail
    return part


def responses_message_item(role: str, text: str) -> dict[str, object]:
    """Build a single-part text message item for the Responses API."""
    content_type = "output_text" if role == "assistant" else "input_text"
    return {"role": role, "content": [{"type": content_type, "text": text}]}


def convert_responses_tools(tools: list[dict[str, object]]) -> list[dict[str, object]]:
    """Convert Chat Completions tool definitions to Responses tool definitions."""
    converted: list[dict[str, object]] = []
    for tool in tools:
        function = tool.get("function")
        if tool.get("type") == "function" and isinstance(function, dict):
            converted.append(
                {
                    "type": "function",
                    "name": function.get("name"),
                    "description": function.get("description", ""),
                    "parameters": function.get("parameters", {}),
                    "strict": None,
                }
            )
        else:
            converted.append(tool)
    return converted


def count_message_images(messages: list[Message]) -> int:
    """Count image_url content parts across a message list."""
    return sum(
        1
        for message in messages
        if isinstance(message.content, list)
        for part in message.content
        if isinstance(part, dict) and part.get("type") == "image_url"
    )
