"""Encode typed ToolOutcome values into MCP CallToolResult responses."""

from __future__ import annotations

import base64
import binascii
import json
from typing import assert_never, cast

from mcp.types import CallToolResult, ContentBlock, ImageContent, TextContent

from yoke._json import is_json_dict
from yoke.mcp.results import mcp_result_text
from yoke.mcp_server.files import MAX_VIEW_IMAGE_BYTES, validate_image_bytes
from yoke.mcp_server.results.contracts import (
    BatchOutcome,
    DirectJsonOutcome,
    ImageOutcome,
    OutcomeKind,
    ProcessErrorOutcome,
    ProcessPageOutcome,
    ProcessRecipeOutcome,
    ProjectedJsonOutcome,
    ToolOutcome,
    is_process_page,
)
from yoke.mcp_server.results.store import ResultStore, project_batch

_VALID_PROCESS_REASONS = frozenset(
    {"completed", "output", "deadline", "snapshot", "error", "cancelled"}
)
_OUTCOME_SCALAR_KEYS = (
    "ok",
    "session_id",
    "running",
    "exit_code",
    "timed_out",
    "cancelled",
    "input_written",
    "input_bytes_written",
)


def classify_outcome(
    result: dict[str, object],
    *,
    outcome_kind: OutcomeKind,
    budget: int = 32_000,
    legacy_text: bool = False,
) -> ToolOutcome:
    """Build a strictly typed ToolOutcome from a tool's declared outcome kind."""
    projected = ProjectedJsonOutcome(
        payload=result, budget=budget, legacy_text=legacy_text
    )
    match outcome_kind:
        case "direct_json":
            return DirectJsonOutcome(payload=result)
        case "image":
            return ImageOutcome(payload=result)
        case "projected_json":
            return projected
        case "batch":
            if result.get("ok"):
                return BatchOutcome(
                    payload=result, budget=budget, legacy_text=legacy_text
                )
            return projected
        case "process":
            if is_process_page(result):
                return ProcessPageOutcome(payload=result)
            return ProcessErrorOutcome(payload=result, budget=budget)
        case "process_recipe":
            execution = result.get("execution")
            if is_json_dict(execution) and is_process_page(execution):
                report = {
                    key: item for key, item in result.items() if key != "execution"
                }
                return ProcessRecipeOutcome(
                    report=report, execution=execution, budget=budget
                )
            return projected
        case _ as unreachable:
            assert_never(unreachable)


def encode_outcome(outcome: ToolOutcome, store: ResultStore) -> CallToolResult:
    """Encode a typed ToolOutcome exhaustively into a CallToolResult."""
    match outcome:
        case DirectJsonOutcome(payload=payload):
            return encode_json_result(payload)
        case ImageOutcome(payload=payload):
            return _encode_image_result(payload)
        case ProjectedJsonOutcome(
            payload=payload, budget=budget, legacy_text=legacy_text
        ):
            value, images = _extract_downstream_media(payload)
            projected = store.project(value, limit=budget)
            return _build_structured_result(
                projected, images=images, json_text=legacy_text
            )
        case BatchOutcome(payload=payload, budget=budget, legacy_text=legacy_text):
            value, images = _extract_downstream_media(payload)
            projected = project_batch(value, store, budget)
            return _build_structured_result(
                projected, images=images, json_text=legacy_text
            )
        case ProcessPageOutcome(payload=payload):
            return _build_structured_result(payload, images=[], json_text=True)
        case ProcessErrorOutcome(payload=payload, budget=budget):
            projected = _project_process_outcome(payload, store, budget)
            return _build_structured_result(projected, images=[], json_text=True)
        case ProcessRecipeOutcome(report=report, execution=execution, budget=budget):
            projected_report = _project_recipe_report(report, store, budget)
            merged = {**projected_report, "execution": execution}
            return _build_structured_result(merged, images=[], json_text=True)
        case _ as unreachable:
            assert_never(unreachable)


def encode_json_result(result: dict[str, object]) -> CallToolResult:
    """Encode a direct JSON payload without retention projection."""
    text = json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str)
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=result,
        is_error=not bool(result.get("ok", True)),
    )


def _encode_image_result(result: dict[str, object]) -> CallToolResult:
    if not bool(result.get("ok", True)):
        return encode_json_result(result)
    data = result.get("data_base64")
    mime_type = result.get("mime_type")
    byte_count = result.get("bytes")
    if not isinstance(data, str) or not data:
        raise TypeError("image data_base64 must be a non-empty string")
    if not isinstance(mime_type, str) or not mime_type.startswith("image/"):
        raise TypeError("image mime_type must be an image MIME type")
    if not isinstance(byte_count, int) or isinstance(byte_count, bool):
        raise TypeError("image bytes must be an integer")
    try:
        decoded_size = len(base64.b64decode(data, validate=True))
    except (binascii.Error, ValueError) as exc:
        raise ValueError("image data_base64 is invalid") from exc
    if decoded_size != byte_count:
        raise ValueError("image byte count does not match data_base64")
    return CallToolResult(
        content=[ImageContent(type="image", data=data, mime_type=mime_type)],
        is_error=False,
    )


def _build_structured_result(
    value: dict[str, object],
    *,
    images: list[ContentBlock],
    json_text: bool,
) -> CallToolResult:
    ok = bool(value.get("ok", True))
    if json_text:
        summary = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    elif ok:
        summary = "Completed. See structuredContent for results."
    else:
        summary = "Operation failed. See structuredContent for errors."
    content: list[ContentBlock] = [TextContent(type="text", text=summary), *images]
    return CallToolResult(content=content, structured_content=value, is_error=not ok)


def _extract_downstream_media(
    result: dict[str, object],
) -> tuple[dict[str, object], list[ContentBlock]]:
    value = dict(result)
    blocks = value.get("content")
    if not isinstance(blocks, list):
        return value, []
    images: list[ContentBlock] = []
    projected: list[object] = []
    remaining = MAX_VIEW_IMAGE_BYTES
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "image":
            image_block, summary, used = _validate_downstream_image(
                cast(dict[str, object], block), remaining
            )
            remaining -= used
            images.append(image_block)
            projected.append(summary)
        else:
            projected.append(block)
    value["content"] = mcp_result_text({"content": projected})
    value["media"] = [
        item
        for item in projected
        if isinstance(item, dict) and item.get("type") == "image"
    ]
    return value, images


def _validate_downstream_image(
    block: dict[str, object], remaining: int
) -> tuple[ImageContent, dict[str, object], int]:
    data = block.get("data", "")
    if not isinstance(data, str) or len(data) > (remaining * 4 // 3 + 4):
        raise ValueError("Downstream image exceeds response budget")
    decoded = base64.b64decode(data, validate=True)
    if len(decoded) > remaining:
        raise ValueError("Downstream images exceed response budget")
    mime = validate_image_bytes(decoded)
    if mime != block.get("mimeType"):
        raise ValueError("Downstream image MIME type does not match bytes")
    return (
        ImageContent(type="image", data=data, mime_type=mime),
        {"type": "image", "mimeType": mime, "bytes": len(decoded)},
        len(decoded),
    )


def _project_recipe_report(
    report: dict[str, object], store: ResultStore, budget: int
) -> dict[str, object]:
    try:
        return store.project(report, limit=budget)
    except ValueError as exc:
        return {
            "ok": report.get("ok", True),
            "report_omitted": True,
            "report_error": str(exc),
        }


def _outcome_metadata(value: dict[str, object]) -> dict[str, object]:
    """Keep small operation outcomes outside projected, possibly huge error text."""
    outcome: dict[str, object] = {
        key: value[key]
        for key in _OUTCOME_SCALAR_KEYS
        if key in value and (value[key] is None or type(value[key]) in {bool, int})
    }
    reason = value.get("reason")
    if isinstance(reason, str) and reason in _VALID_PROCESS_REASONS:
        outcome["reason"] = reason
    items = value.get("items")
    if isinstance(items, list):
        outcome["items"] = [
            _outcome_metadata(cast(dict[str, object], item))
            for item in items[:16]
            if isinstance(item, dict)
        ]
    return outcome


def _project_process_outcome(
    value: dict[str, object], store: ResultStore, budget: int
) -> dict[str, object]:
    outcome = _outcome_metadata(value)
    reserve = len(json.dumps(outcome, ensure_ascii=True)) + 2
    try:
        projected = store.project(value, limit=max(0, budget - reserve))
    except ValueError:
        return {
            "ok": value.get("ok", True),
            "reason": "error",
            "truncated": True,
            "error": "Process result exceeds the available retention budget",
            **outcome,
        }
    if projected.get("truncated"):
        return {**projected, **outcome}
    return projected
