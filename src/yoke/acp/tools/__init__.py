"""Project native tool events into self-contained, client-readable ACP updates."""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from collections.abc import Callable, Mapping
from pathlib import PurePosixPath, PureWindowsPath

from yoke._json import is_json_dict
from yoke.acp.tools.output import output_content

type _MetaHandler = Callable[[str, dict[str, object]], tuple[str, str, list[str]]]

_FILE_KINDS = {
    "read": "read",
    "read_file": "read",
    "write": "edit",
    "edit": "edit",
    "apply_patch": "edit",
}
_FILE_VERBS = {
    "read": "Read file",
    "edit": "Change files",
    "delete": "Delete file",
}
_PATCH_PATH = re.compile(
    r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.MULTILINE
)


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _tool_call_id(value: str) -> str:
    # Only the registry observer owns agent notifications, never model tool IDs.
    return "yoke-tool:" + value if value.startswith("yoke-agent:") else value


def _label(value: str) -> str:
    single_line = " ".join(value.split())
    return single_line if len(single_line) <= 160 else single_line[:157] + "..."


def _strings(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def _arguments(value: object) -> object:
    # Native start events carry the model's JSON argument string; end events
    # carry a parsed mapping. Keep malformed input inspectable on failed calls.
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            pass
    return value


def _process_ids(arguments: Mapping[str, object]) -> str:
    sessions = arguments.get("sessions")
    values = (
        [item.get("session_id") for item in sessions if isinstance(item, Mapping)]
        if isinstance(sessions, list)
        else [arguments.get("session_id")]
    )
    return ", ".join(str(value) for value in values if type(value) is int)


def _file_meta(name: str, arguments: dict[str, object]) -> tuple[str, str, list[str]]:
    kind = (
        "delete"
        if name == "edit" and arguments.get("delete_file") is True
        else _FILE_KINDS[name]
    )
    if name == "apply_patch":
        paths = list(dict.fromkeys(_PATCH_PATH.findall(_text(arguments.get("input")))))
        if paths:
            arguments.setdefault("path", paths[0])
    else:
        path = _text(arguments.get("path"))
        paths = [path] if path else []
    verb = _FILE_VERBS[kind]
    return (f"{verb} · {paths[0]}" if paths else verb), kind, paths


def _exec_meta(name: str, arguments: dict[str, object]) -> tuple[str, str, list[str]]:
    if name == "python_exec":
        # Keep the script in code rather than duplicating it in the label.
        command = _text(arguments.get("python_executable")) or "python"
    else:
        command = _text(arguments.get("cmd")) or _text(arguments.get("command"))
        if not command and (argv := _strings(arguments.get("argv"))):
            command = shlex.join(argv)
    if command:
        # ACP-only display aliases let stock clients recognize Yoke's
        # cmd/argv and patterns without changing native/provider inputs.
        arguments.setdefault("command", command)
    return (f"Run · {command}" if command else "Run command"), "execute", []


def _search_meta(
    _name: str, arguments: dict[str, object]
) -> tuple[str, str, list[str]]:
    query = (
        _text(arguments.get("pattern"))
        or " | ".join(_strings(arguments.get("patterns")))
        or ", ".join(_strings(arguments.get("paths")))
        or "files"
    )
    arguments.setdefault("query", query)
    return f"Search files · {query}", "search", []


def _process_meta(
    name: str, arguments: dict[str, object]
) -> tuple[str, str, list[str]]:
    verbs = {
        "process_read": (
            "Read process output"
            if arguments.get("wait_ms") == 0
            else "Monitoring processes"
        ),
        "process_input": "Send process input",
        "process_cancel": "Stop process",
    }
    ids = _process_ids(arguments)
    verb = verbs[name]
    return (f"{verb} · {ids}" if ids else verb), "other", []


def _mcp_call_meta(
    _name: str, arguments: dict[str, object]
) -> tuple[str, str, list[str]]:
    target = ".".join(
        value for key in ("server", "tool") if (value := _text(arguments.get(key)))
    )
    return (target or "Call MCP tool"), "other", []


def _mcp_inspect_meta(
    _name: str, arguments: dict[str, object]
) -> tuple[str, str, list[str]]:
    server = _text(arguments.get("server"))
    title = f"Inspect MCP tools · {server}" if server else "Inspect MCP tools"
    return title, "other", []


def _skill_meta(_name: str, arguments: dict[str, object]) -> tuple[str, str, list[str]]:
    skills = ", ".join(_strings(arguments.get("load")))
    return (f"Load skills · {skills}" if skills else "List skills"), "other", []


_HANDLERS: dict[str, _MetaHandler] = {
    **dict.fromkeys(_FILE_KINDS, _file_meta),
    "command_exec": _exec_meta,
    "python_exec": _exec_meta,
    "rg": _search_meta,
    "fd": _search_meta,
    "process_read": _process_meta,
    "process_input": _process_meta,
    "process_cancel": _process_meta,
    "mcp_call": _mcp_call_meta,
    "mcp_inspect": _mcp_inspect_meta,
    "skill": _skill_meta,
}


def _resolve_locations(
    paths: list[str], kind: str, arguments: Mapping[str, object], cwd: str | None
) -> list[dict[str, object]]:
    # Only use the native session's workspace, never the ACP process cwd.
    # Without that identity, relative paths remain labels, not file locations.
    locations: list[dict[str, object]] = []
    offset = arguments.get("offset")
    line = (
        offset
        if kind == "read" and type(offset) is int and 0 < offset <= 0xFFFFFFFF
        else None
    )
    for path in paths[:8]:
        if not (
            PurePosixPath(path).is_absolute() or PureWindowsPath(path).is_absolute()
        ):
            if not cwd or not PurePosixPath(cwd).is_absolute():
                continue
            path = posixpath.normpath(posixpath.join(cwd, path))
        location: dict[str, object] = {"path": path}
        if line is not None:
            location["line"] = line
        locations.append(location)
    return locations


def _metadata(
    name: str, raw_input: object, cwd: str | None = None
) -> dict[str, object]:
    if name == "apply_patch" and isinstance(raw_input, str):
        # Native patch tools also accept a raw patch or a JSON string, not only
        # an object. Normalize only the display copy, as native parsing does.
        raw_input = {"input": raw_input}
    arguments: dict[str, object] = dict(raw_input) if is_json_dict(raw_input) else {}
    handler = _HANDLERS.get(name)
    title, kind, paths = (
        handler(name, arguments)
        if handler is not None
        else (name or "Tool", "other", [])
    )
    return {
        "title": _label(title),
        "kind": kind,
        "rawInput": arguments if isinstance(raw_input, dict) else raw_input,
        # An empty list also clears a pre-hook target on a completion update.
        "locations": _resolve_locations(paths, kind, arguments, cwd),
    }


class ToolCallProjector:
    """Retain only in-flight display metadata, scoped to one ACP prompt."""

    def __init__(self, cwd: str | None = None) -> None:
        self.cwd = cwd
        self._pending: dict[str, dict[str, object]] = {}
        self._completed: set[str] = set()

    def has_started(self, call_id: str) -> bool:
        return call_id in self._pending or call_id in self._completed

    def has_completed(self, call_id: str) -> bool:
        return call_id in self._completed

    def update(self, *, start: bool, data: Mapping[str, object]) -> dict[str, object]:
        call_id = str(data["tool_call_id"])
        name = _text(data.get("tool_name"))
        if start:
            metadata = _metadata(name, _arguments(data.get("tool_arguments")), self.cwd)
            self._pending[call_id] = metadata
        else:
            self._completed.add(call_id)
            previous = self._pending.pop(call_id, None)
            executed = data.get("executed_arguments")
            metadata = (
                _metadata(name, _arguments(executed), self.cwd)
                if name and executed is not None
                else previous or _metadata(name, None, self.cwd)
            )
        # Repeat identity on completion. Some clients derive presentation from
        # each delta before merging it, otherwise output replaces the row label.
        update: dict[str, object] = {
            **metadata,
            "sessionUpdate": "tool_call" if start else "tool_call_update",
            "toolCallId": _tool_call_id(call_id),
            "status": (
                "in_progress"
                if start
                else ("completed" if data.get("ok") else "failed")
            ),
        }
        if not start:
            result = data.get("result")
            update["rawOutput"] = (
                {"toolResult": result}
                if isinstance(result, dict) and result.get("type") == "yoke_agent"
                else result
            )
            update["content"] = output_content(result)
        return update

    def finish(self, *, interrupted: bool) -> list[dict[str, object]]:
        """Close unconfirmed calls without inventing a successful native result."""
        message = (
            "Tool call interrupted; no final result was received."
            if interrupted
            else "Tool result unavailable after the turn ended."
        )
        updates: list[dict[str, object]] = [
            {
                **metadata,
                "sessionUpdate": "tool_call_update",
                "toolCallId": _tool_call_id(call_id),
                "status": "failed",
                "content": output_content(message),
            }
            for call_id, metadata in self._pending.items()
        ]
        self._pending.clear()
        return updates
