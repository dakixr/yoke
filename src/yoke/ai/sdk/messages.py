"""SDK message, multimodal part, and prompt result builders."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from yoke.agent.loop.types import AgentResult as RuntimeAgentResult
from yoke.agent.models import (
    Message,
    MessageContentPart,
    MessageImageURL,
    MessageImageURLContentPart,
    MessageLocalImageContentPart,
    MessageTextContentPart,
)
from yoke.ai.sdk.types import AgentResult, Image


def text_part(text: str) -> MessageTextContentPart:
    """Create a text content part for a multimodal user message."""
    return MessageTextContentPart(text=text)


def image_part(
    path: str | Path,
    *,
    label: str | None = None,
    detail: str | None = None,
) -> MessageLocalImageContentPart:
    """Create a local image content part from a filesystem path."""
    return MessageLocalImageContentPart(
        path=str(Path(path).expanduser().resolve()),
        label=label,
        detail=detail,
    )


def remote_image_part(
    image_url: str,
    *,
    detail: str | None = None,
) -> MessageImageURLContentPart:
    """Create a remote or data-URL image content part."""
    return MessageImageURLContentPart(
        image_url=MessageImageURL(url=image_url),
        detail=detail,
    )


def build_user_message(
    text: str = "",
    *,
    images: Sequence[str | Path] = (),
    image_urls: Sequence[str] = (),
) -> Message:
    """Build a user message with optional local and remote image inputs."""
    normalized_images, normalized_urls = normalize_image_inputs(
        images=images, image_urls=image_urls
    )
    return build_user_message_from_images(
        text, images=normalized_images, image_urls=normalized_urls
    )


def normalize_image_inputs(
    *,
    images: Sequence[Image | str | Path],
    image_urls: Sequence[str],
) -> tuple[list[Image], list[str]]:
    """Normalize explicit Image values and path shortcuts."""
    normalized_images = [
        image if isinstance(image, Image) else Image.from_path(image)
        for image in images
    ]
    return normalized_images, list(image_urls)


def build_user_message_from_images(
    text: str = "",
    *,
    images: Sequence[Image] = (),
    image_urls: Sequence[str] = (),
) -> Message:
    """Build a multimodal user message from SDK image inputs."""
    if not images and not image_urls:
        return Message.user(text)

    content: list[MessageContentPart] = []
    if text:
        content.append(text_part(text))
    for image_index, image in enumerate(images, start=1):
        part = image.content
        if isinstance(part, MessageLocalImageContentPart):
            copied = part.model_copy(deep=True)
            if copied.label is None:
                copied.label = f"[Image #{image_index}]"
            content.append(copied)
        else:
            content.append(part)
    content.extend(remote_image_part(image_url) for image_url in image_urls)
    return Message.user(content)


def append_text_to_user_message(message: Message, text: str) -> Message:
    """Return a user message with text appended as text content."""
    copied = message.model_copy(deep=True)
    if isinstance(copied.content, list):
        copied.content.append(MessageTextContentPart(text=text))
    elif isinstance(copied.content, str):
        copied.content = f"{copied.content}\n\n{text}"
    else:
        copied.content = text
    return copied


def build_prompt_message[StructuredT](
    prompt: str,
    *,
    images: Sequence[Image | str | Path],
    image_urls: Sequence[str],
    output_type: type[StructuredT] | None,
) -> Message | None:
    """Build an explicit user message when SDK options require one."""
    from yoke.ai.sdk.structured import append_structured_output_instructions

    normalized_images, normalized_urls = normalize_image_inputs(
        images=images,
        image_urls=image_urls,
    )
    user_message = (
        build_user_message_from_images(
            prompt, images=normalized_images, image_urls=normalized_urls
        )
        if normalized_images or normalized_urls
        else None
    )
    if output_type is not None:
        return append_structured_output_instructions(
            user_message or Message.user(prompt),
            output_type=output_type,
        )
    return user_message


def to_agent_result[StructuredT](
    runtime_result: RuntimeAgentResult,
    *,
    output_type: type[StructuredT] | None,
) -> AgentResult[StructuredT]:
    """Convert a runtime result into the public SDK result type."""
    from yoke.ai.sdk.structured import parse_structured_output

    structured = parse_structured_output(
        runtime_result.output,
        output_type=output_type,
    )
    messages = [message.model_copy(deep=True) for message in runtime_result.messages]
    message = messages[-1] if messages else Message.assistant(runtime_result.output)
    return AgentResult(
        message=message,
        output=runtime_result.output,
        messages=messages,
        iterations=runtime_result.iterations,
        status=runtime_result.status,
        conversation_entries=(
            None
            if runtime_result.conversation_entries is None
            else [
                entry.model_copy(deep=True)
                for entry in runtime_result.conversation_entries
            ]
        ),
        structured=structured,
    )
