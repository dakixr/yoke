"""Decode ACP inline input without dereferencing client-supplied resource URIs."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass

from acp import RequestError
from pydantic import BaseModel

from yoke._json import is_mapping
from yoke.agent.attachments import (
    IMAGE_MIMES,
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS,
    attachment_mime,
    attachment_name,
    validate_attachment,
)

# Leave room for JSON escaping, metadata and the RPC envelope below ACP's 50 MiB.
MAX_INLINE_BYTES = 32 * 1024 * 1024
MAX_PROMPT_JSON_BYTES = 48 * 1024 * 1024

type HistoryUpdate = Callable[[str, dict[str, object]], Awaitable[None]]


@dataclass(frozen=True)
class InlineAttachment:
    name: str
    mime: str
    data: bytes


@dataclass(frozen=True)
class DecodedPrompt:
    text: str
    attachments: list[InlineAttachment]
    continuation: bool = False


def decode_prompt(
    blocks: Sequence[object], meta: Mapping[str, object], *, images: bool
) -> DecodedPrompt:
    """Validate the entire input before uploads or model-visible admission."""
    try:
        marker = meta.get("yokeContinuation", False)
        if not isinstance(marker, bool):
            raise ValueError("yokeContinuation must be a boolean")
        if marker:
            if blocks:
                raise ValueError("Continuation requires prompt:[]")
            return DecodedPrompt("", [], True)
        values: list[object] = [
            block.model_dump(mode="json", by_alias=True, exclude_none=True)
            if isinstance(block, BaseModel)
            else block
            for block in blocks
        ]
        if len(json.dumps(values, ensure_ascii=True).encode()) > MAX_PROMPT_JSON_BYTES:
            raise ValueError("ACP prompt exceeds the inline JSON limit")
        joined, attachments = _decode_blocks(values, images=images)
        if len(joined.encode()) > 1024 * 1024:
            raise ValueError("Prompt text exceeds the native limit")
        if not joined.strip() and not attachments:
            raise ValueError("Empty prompt requires explicit continuation")
        return DecodedPrompt(joined, attachments)
    except (ValueError, TypeError, AttributeError, binascii.Error) as exc:
        raise RequestError(-32602, str(exc)) from None


def _decode_blocks(
    values: Sequence[object], *, images: bool
) -> tuple[str, list[InlineAttachment]]:
    text: list[str] = []
    attachments: list[InlineAttachment] = []
    total = 0
    for block in values:
        if not is_mapping(block):
            raise ValueError("Invalid ACP content block")
        if block.get("type") == "text":
            value = block.get("text")
            if not isinstance(value, str):
                raise ValueError("Invalid text block")
            text.append(value)
            continue
        attachment, size = _decode_attachment(
            block, images=images, count=len(attachments)
        )
        total += size
        if total > MAX_INLINE_BYTES:
            raise ValueError("ACP attachments exceed the aggregate limit")
        attachments.append(attachment)
    return "".join(text), attachments


def _decode_attachment(
    block: Mapping[str, object], *, images: bool, count: int
) -> tuple[InlineAttachment, int]:
    kind = block.get("type")
    if kind not in {"image", "resource"}:
        raise ValueError("Unsupported ACP content type")
    if count >= MAX_ATTACHMENTS:
        raise ValueError("Prompt accepts at most 20 attachments")
    resource = block if kind == "image" else block.get("resource")
    if not is_mapping(resource):
        raise ValueError("Invalid embedded resource")
    raw_mime = resource.get("mimeType", "application/octet-stream")
    if not isinstance(raw_mime, str):
        raise ValueError("Invalid attachment MIME type")
    mime = attachment_mime(raw_mime)
    if kind == "image" and not mime.startswith("image/"):
        raise ValueError("Image block requires an image MIME type")
    if mime.startswith("image/") and not images:
        raise ValueError("Selected model does not support image inputs")
    data = _decode_attachment_data(kind, resource)
    validate_attachment(data, mime)
    raw_meta = block.get("_meta")
    metadata = raw_meta if isinstance(raw_meta, Mapping) else {}
    name = metadata.get("yokeAttachmentName", "attachment" + IMAGE_MIMES.get(mime, ""))
    if not isinstance(name, str):
        raise ValueError("Invalid attachment name")
    return InlineAttachment(attachment_name(name), mime, data), len(data)


def _decode_attachment_data(kind: object, resource: Mapping[str, object]) -> bytes:
    if kind == "resource" and "text" in resource:
        if "blob" in resource or not isinstance(resource["text"], str):
            raise ValueError("Ambiguous or invalid embedded resource")
        return resource["text"].encode("utf-8")
    encoded = resource.get("data" if kind == "image" else "blob")
    if not isinstance(encoded, str) or len(encoded) > 4 * (
        (MAX_ATTACHMENT_BYTES + 2) // 3
    ):
        raise ValueError("Missing or oversized attachment base64")
    return base64.b64decode(encoded, validate=True)


def history_content(block: Mapping[str, object]) -> dict[str, object]:
    """Project persisted image snapshots back to standard ACP content."""
    if block.get("type") == "text":
        return dict(block)
    if block.get("type") == "image":
        raw_uri = block.get("uri")
        uri = raw_uri if isinstance(raw_uri, str) else ""
        if uri.startswith("data:") and ";base64," in uri:
            mime, data = uri[5:].split(";base64,", 1)
            return {
                "type": "image",
                "mimeType": mime,
                "data": data,
                "_meta": {"yokeAttachmentName": block["name"]},
            }
    raise RequestError(-32001, "Native history contains an unavailable content payload")


async def replay_history(
    session_id: str,
    messages: Sequence[Mapping[str, object]],
    update: HistoryUpdate,
) -> None:
    """Replay saved chat content independently of the live observation roster."""
    for message in messages:
        msg_type = message.get("type")
        if msg_type not in ("user", "assistant"):
            continue
        kind = "user_message_chunk" if msg_type == "user" else "agent_message_chunk"
        raw_content = message.get("content")
        if not isinstance(raw_content, list):
            continue
        for block in raw_content:
            if not is_mapping(block):
                continue
            await update(
                session_id,
                {
                    "sessionUpdate": kind,
                    "messageId": message["id"],
                    "content": history_content(block),
                },
            )
