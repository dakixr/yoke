"""MCP-specific local tool adapters for commands, search, and bounded reads."""

from __future__ import annotations

import sys
import threading
from copy import deepcopy
from pathlib import Path
from typing import cast, override

from pydantic import ConfigDict
from pydantic.config import JsonDict

from yoke.agent.tools.command import ExecCommandTool
from yoke.agent.tools.fd import FdTool
from yoke.agent.tools.processes import ProcessInputTool
from yoke.agent.tools.rg import RipgrepTool


def _command_schema(schema: JsonDict) -> None:
    # Some MCP clients lose named fields when projecting a root-level union.
    # Keep a plain object. The runtime still enforces exactly one command mode.
    # Pydantic generated these objects from ExecCommandTool, so the casts hold.
    schema.pop("anyOf", None)
    properties = cast(dict[str, JsonDict], schema["properties"])
    properties["command"] = {
        **deepcopy(properties["cmd"]),
        "description": "Legacy alias for cmd. Do not combine with cmd or argv.",
        "deprecated": True,
    }
    for variant in cast(list[JsonDict], properties["argv"]["anyOf"]):
        if variant.get("type") == "array":
            cast(JsonDict, variant["items"])["minLength"] = 1


class MCPExecCommandTool(ExecCommandTool):
    """Use cmd for shell text or argv for direct arguments, never both."""

    model_config = ConfigDict(extra="forbid", json_schema_extra=_command_schema)

    @override
    def _error(self, error: str, **payload: object) -> dict[str, object]:
        result = super()._error(error, **payload)
        if isinstance(sys.exception(), PermissionError):
            result["error_code"] = "OS_PERMISSION_DENIED"
        return result


class MCPProcessInputTool(ProcessInputTool):
    # Reject extra arguments without adding a description to the input schema.
    model_config = ConfigDict(extra="forbid")


class MCPRipgrepTool(RipgrepTool):
    """Expose typed ripgrep search without local configuration hooks."""

    read_rg_config = False

    description = (
        "Search file contents or list files using typed ripgrep options. Use "
        "patterns, paths, globs, types, context, mode, limit, and sort directly. "
        "Use command_exec for shell pipelines or command execution."
    )


class MCPFdTool(FdTool):
    """Expose typed read-only fd file discovery."""

    description = (
        "Find files and directories using typed fd options such as pattern, "
        "paths, types, extensions, depth, excludes, limit, and sort. Use "
        "command_exec for shell pipelines or command execution."
    )


def execute_search(
    tool: MCPFdTool | MCPRipgrepTool, cancel: threading.Event | None
) -> dict[str, object]:
    """Run a bounded, cancellable search for composed MCP reads."""
    return tool.run(
        cancel=cancel if cancel is not None else threading.Event(),
        capture_limit=4 * 1024 * 1024,
    )


def read_local_file(
    root: Path,
    *,
    path: str,
    offset: int | None = None,
    limit: int | None = None,
) -> dict[str, object]:
    """Read bounded UTF-8 file lines without agent-facing placeholders."""
    resolved = Path(path).expanduser()
    resolved = (
        (root / resolved).resolve()
        if not resolved.is_absolute()
        else resolved.resolve()
    )
    start_line = offset or 1
    line_limit = limit or 150
    if not resolved.is_file():
        raise ValueError("Path is not a regular file")
    with resolved.open("rb") as handle:
        raw = handle.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("File exceeds 4 MiB internal read limit; use a bounded search")
    text = raw.decode("utf-8")
    if "\x00" in text:
        raise ValueError("File is not UTF-8 text")
    lines = text.split("\n")
    if start_line > len(lines):
        raise ValueError("Offset is beyond end of file")
    end = min(len(lines), start_line - 1 + line_limit)
    return {
        "ok": True,
        "path": str(resolved),
        "offset": start_line,
        "limit": line_limit,
        "content": "\n".join(lines[start_line - 1 : end]),
        "total_lines": len(lines),
        "complete": end == len(lines),
        "next_offset": end + 1 if end < len(lines) else None,
    }
