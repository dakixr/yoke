"""Rendering and truncation helpers for context compaction."""

from __future__ import annotations

from yoke.agent.compaction.types import (
    COMPACTION_SUMMARY_PROMPT,
    DEFAULT_HANDOFF_TARGET_TOKENS,
    TOKEN_WIDTH_GUESS,
    CompactionPreparation,
)
from yoke.agent.models import Message

USER_MESSAGE_TRUNCATION_SUFFIX = (
    "\n\n[Earlier part of this user message was truncated during context compaction.]"
)


def build_compaction_summary_prompt(target_tokens: int) -> str:
    """Build the appended handoff instruction for one target size."""
    if target_tokens <= 0:
        raise ValueError("Compaction handoff target must be positive.")

    return COMPACTION_SUMMARY_PROMPT.replace(
        f"{DEFAULT_HANDOFF_TARGET_TOKENS:,} estimated tokens",
        f"{target_tokens:,} estimated tokens",
        1,
    )


def summary_source_text(preparation: CompactionPreparation) -> str:
    """Render legacy flattened input outside the runtime compaction path."""
    lines = [
        "Summarize this visible transcript for handoff.",
        "",
        "Visible transcript before compaction:",
    ]
    for message in preparation.messages_to_summarize:
        rendered = render_message(message)
        if rendered:
            lines.append(rendered)
    if preparation.boundary == "split_turn" and preparation.turn_prefix_messages:
        lines.extend(["", "Current turn prefix before the kept recent messages:"])
        for message in preparation.turn_prefix_messages:
            rendered = render_message(message)
            if rendered:
                lines.append(rendered)
    return "\n".join(lines).strip()


def render_message(message: Message) -> str:
    """Render a message to a human-readable string for summarization."""
    parts: list[str] = []
    text_content = message.text_content()
    if text_content:
        rendered_content = truncate_text(text_content, limit=600)
        parts.append(f"[{message.role.capitalize()}] {rendered_content}")
    if message.tool_calls:
        calls = [
            f"{tool_call.function.name}("
            f"{truncate_text(tool_call.function.arguments, limit=200)})"
            for tool_call in message.tool_calls
        ]
        parts.append(f"[Assistant tool calls] {'; '.join(calls)}")
    if message.role == "tool" and not message.content:
        parts.append(f"[Tool {message.tool_call_id or 'result'}] (empty result)")
    return "\n".join(parts)


def truncate_text(text: str, *, limit: int) -> str:
    """Truncate and normalize whitespace in text to a character limit."""
    normalized = " ".join(text.split())
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 3].rstrip() + "..."


def truncate_message_to_token_budget(
    message: Message,
    *,
    token_budget: int,
) -> Message | None:
    """Truncate a message's content to fit within the given token budget."""
    if token_budget <= 0 or message.content is None:
        return None

    char_budget = max(0, (token_budget - 1) * TOKEN_WIDTH_GUESS)
    text_content = message.text_content()
    if not text_content:
        return None
    suffix = USER_MESSAGE_TRUNCATION_SUFFIX
    usable = max(0, char_budget - len(suffix))
    if usable <= 0:
        return None
    return Message.user(text_content[-usable:].lstrip() + suffix)
