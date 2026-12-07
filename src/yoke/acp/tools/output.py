"""Readable, bounded ACP display output; native structured results stay intact."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping

from yoke._json import is_mapping

# Stay below clients' 8,000 UTF-16-unit tail limit, including Unicode and the
# marker, so client-side truncation does not remove the beginning again.
DISPLAY_BYTES = 7_500
_TRUNCATED = "\n\n[Display output truncated]\n\n"
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")

type _Extractor = Callable[[Mapping[str, object], int], list[str] | None]


def _render_special(value: Mapping[str, object]) -> str | None:
    text = value.get("text")
    if not isinstance(text, str):
        return None
    if value.get("type") == "text":
        return text
    # Native rg matches are structured records, not already formatted lines.
    path = value.get("path")
    if isinstance(path, str):
        line = value.get("line")
        location = f"{path}:{line}" if type(line) is int else path
        return f"{location}: {text}"
    return None


def _process_header(value: Mapping[str, object]) -> str | None:
    if "session_id" not in value or "status" not in value:
        return None
    status = f"Process {value['session_id']} · {value['status']}"
    if value.get("exit_code") is not None:
        status += f" · exit {value['exit_code']}"
    if value.get("timed_out") is True:
        status += " · timed out"
    return status


def _extract_output(value: Mapping[str, object], depth: int) -> list[str] | None:
    output = value.get("output")
    return [_render(output, depth)] if isinstance(output, (str, list)) else None


def _extract_streams(value: Mapping[str, object], depth: int) -> list[str] | None:
    if "stdout" in value or "stderr" in value:
        return [_render(value.get(key), depth) for key in ("stdout", "stderr")]
    return None


def _extract_content(value: Mapping[str, object], depth: int) -> list[str] | None:
    return [_render(value["content"], depth)] if "content" in value else None


def _extract_items(value: Mapping[str, object], depth: int) -> list[str] | None:
    items = value.get("items")
    return [_render(items, depth)] if isinstance(items, list) else None


def _extract_result(value: Mapping[str, object], depth: int) -> list[str] | None:
    result = value.get("result")
    return [_render(result, depth)] if isinstance(result, (dict, list)) else None


_BODY_EXTRACTORS: tuple[_Extractor, ...] = (
    _extract_output,
    _extract_streams,
    _extract_content,
    _extract_items,
    _extract_result,
)


def _render_dict(value: Mapping[str, object], depth: int) -> str | None:
    if (special := _render_special(value)) is not None:
        return special
    pieces: list[str] = []
    if value.get("error"):
        pieces.append("Error: " + _render(value["error"], depth + 1))
    if (header := _process_header(value)) is not None:
        pieces.append(header)
    for extractor in _BODY_EXTRACTORS:
        if (extracted := extractor(value, depth + 1)) is not None:
            pieces.extend(extracted)
            break
    return "\n\n".join(piece for piece in pieces if piece) if pieces else None


def _render(value: object, depth: int = 0) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if depth < 8 and isinstance(value, list):
        items = (
            [*value[:32], f"[{len(value) - 64} entries omitted]", *value[-32:]]
            if len(value) > 64
            else value
        )
        return "\n".join(p for item in items if (p := _render(item, depth + 1)))
    if (
        depth < 8
        and is_mapping(value)
        and (rendered := _render_dict(value, depth)) is not None
    ):
        return rendered
    return json.dumps(value, ensure_ascii=False, indent=2)


def output_content(result: object) -> list[dict[str, object]]:
    """Keep text as text and put truncation between a useful head and tail."""
    text = _ANSI.sub("", _render(result))
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) > DISPLAY_BYTES:
        budget = DISPLAY_BYTES - len(_TRUNCATED.encode("utf-8"))
        head = budget // 2
        text = (
            encoded[:head].decode("utf-8", errors="ignore")
            + _TRUNCATED
            + encoded[-(budget - head) :].decode("utf-8", errors="ignore")
        )
    if not text:
        return []
    return [{"type": "content", "content": {"type": "text", "text": text}}]
