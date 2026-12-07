"""Result compaction helpers for downstream MCP tool calls."""

from __future__ import annotations

import json
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from yoke.agent.truncate import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_LINES,
    format_size,
    truncate_head,
)


def mcp_result_text(result: Mapping[str, object]) -> str:
    """Flatten distinct downstream MCP content into text for the Yoke tool result."""
    parts: list[str] = []
    content = result.get("content")
    if isinstance(content, list):
        parts = [_content_part_text(item) for item in content]
    if parts:
        return "\n\n".join(part for part in parts if part)
    if result.get("structuredContent") is not None:
        return ""
    return json.dumps(result, indent=2, ensure_ascii=False)


def bounded_structured_content(structured: object) -> tuple[object, bool]:
    """Bound structured content and report whether truncation occurred."""
    if structured is None:
        return None, False
    serialized = json.dumps(structured, indent=2, ensure_ascii=False)
    truncation = truncate_head(
        serialized,
        max_lines=DEFAULT_MAX_LINES,
        max_bytes=DEFAULT_MAX_BYTES,
    )
    if not truncation.truncated:
        return structured, False
    return {"truncated": True, "truncation": truncation.to_dict()}, True


def persist_full_mcp_text(text: str, *, server: str, tool: str) -> str:
    """Persist flattened downstream MCP text and return its local path."""
    path = _full_output_path(server=server, tool=tool, suffix=".txt")
    path.write_text(text, encoding="utf-8")
    return str(path)


def persist_full_mcp_result(
    result: Mapping[str, object], *, server: str, tool: str
) -> str:
    """Persist one complete downstream MCP result and return its local path."""
    path = _full_output_path(server=server, tool=tool, suffix=".json")
    path.write_text(
        json.dumps(result, indent=2, ensure_ascii=False, default=str),
        encoding="utf-8",
    )
    return str(path)


def truncate_result_text(text: str) -> tuple[dict[str, object], bool]:
    """Bound downstream text without repeating retained content in metadata."""
    truncation = truncate_head(
        text,
        max_lines=DEFAULT_MAX_LINES,
        max_bytes=DEFAULT_MAX_BYTES,
    )
    content = truncation.content
    if truncation.truncated:
        content = (
            f"{content}\n\n[MCP output truncated: "
            f"{truncation.output_lines} of {truncation.total_lines} lines, "
            f"{format_size(truncation.output_bytes)} of {format_size(truncation.total_bytes)}.]"
        )
    return (
        {"text": content, "truncation": truncation.to_metadata_dict()},
        truncation.truncated,
    )


def add_full_output_path_to_text_result(
    result: dict[str, object], full_output_path: str
) -> None:
    """Add a recovery path to an already-truncated text result in place."""
    text = result.get("text")
    if isinstance(text, str) and text.endswith("]"):
        result["text"] = f"{text[:-1]} Full output saved to: {full_output_path}]"


def _full_output_path(*, server: str, tool: str, suffix: str) -> Path:
    directory = Path(tempfile.gettempdir()) / "yoke-mcp"
    directory.mkdir(parents=True, exist_ok=True)
    safe = f"{time.time_ns()}-{server}-{tool}".replace("/", "_")
    return directory / f"{safe}{suffix}"


def _content_part_text(item: object) -> str:
    if not isinstance(item, dict):
        return str(item)
    match item.get("type"):
        case "text":
            text = item.get("text")
            return text if isinstance(text, str) else ""
        case "image":
            return f"[Image result: {item.get('mimeType', 'unknown')}]"
        case "audio":
            return f"[Audio result: {item.get('mimeType', 'unknown')}]"
        case "resource":
            return _resource_part_text(
                item.get("resource"), cast(dict[str, object], item)
            )
        case _:
            return json.dumps(item, ensure_ascii=False)


def _resource_part_text(resource: object, fallback: dict[str, object]) -> str:
    if not isinstance(resource, dict):
        return json.dumps(fallback, ensure_ascii=False)
    uri = resource.get("uri", "unknown")
    text = resource.get("text")
    if isinstance(text, str):
        return f"[Resource: {uri}]\n{text}"
    return f"[Resource: {uri}]"


def project_tool_result(
    result: Mapping[str, object], *, server: str, tool: str
) -> dict[str, object]:
    """Preserve the established agent-facing downstream projection."""
    text = mcp_result_text(result)
    truncated, text_was_truncated = truncate_result_text(text)
    structured, structured_was_truncated = bounded_structured_content(
        result.get("structuredContent")
    )
    full_output_path: str | None = None
    if text_was_truncated:
        full_output_path = persist_full_mcp_text(text, server=server, tool=tool)
        add_full_output_path_to_text_result(truncated, full_output_path)
    if structured_was_truncated:
        structured_path = persist_full_mcp_result(result, server=server, tool=tool)
        if isinstance(structured, dict):
            cast(dict[str, object], structured)["full_output_path"] = structured_path
        full_output_path = full_output_path or structured_path
    is_error = bool(result.get("isError"))
    payload: dict[str, object] = {
        "ok": not is_error,
        "server": server,
        "tool": tool,
        "content": truncated["text"],
        "isError": is_error,
        "structuredContent": structured,
        "truncation": truncated["truncation"],
    }
    if full_output_path is not None:
        payload["full_output_path"] = full_output_path
    return payload
