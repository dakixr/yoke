"""Complete discovery and raw gateway results for the remote MCP profile only."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping

from yoke.mcp.client import McpToolInfo
from yoke.mcp.config import McpServerConfig, server_supports_tool
from yoke.mcp.manager import McpManager
from yoke.mcp_server.execution.models import Inspect


def schema_hash(schema: Mapping[str, object]) -> str:
    """Compute a stable SHA-256 digest of a JSON schema object."""
    return hashlib.sha256(
        json.dumps(schema, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def inspect(manager: McpManager, request: Inspect) -> dict[str, object]:
    """Discover downstream tools with deterministic pagination and schema hashing."""
    error = manager.refresh_config()
    if error:
        raise ValueError(error)
    configs = [
        server
        for server in manager.servers
        if request.server is None or server.name == request.server
    ]
    if request.server and not configs:
        raise ValueError("Unknown or disabled MCP server")
    entries, errors = _collect_entries(manager, configs, request)
    entries.sort(key=lambda item: (str(item["server"]), str(item["name"])))
    catalog_hash = schema_hash({"entries": entries, "errors": errors})
    page, end = _slice_catalog(entries, catalog_hash, request.cursor, request.limit)
    error_servers = {item["server"] for item in errors}
    servers = [
        {
            "name": config.name,
            "status": "error" if config.name in error_servers else "ready",
            "tools": [item for item in page if item["server"] == config.name],
        }
        for config in configs
    ]
    return {
        "ok": not errors,
        "servers": servers,
        "config_paths": [str(path) for path in manager.config.paths],
        "errors": errors,
        "total": len(entries),
        "catalog_hash": catalog_hash,
        "next_cursor": f"{catalog_hash}:{end}" if end < len(entries) else None,
    }


def _collect_entries(
    manager: McpManager,
    configs: list[McpServerConfig],
    request: Inspect,
) -> tuple[list[dict[str, object]], list[dict[str, str]]]:
    entries: list[dict[str, object]] = []
    errors: list[dict[str, str]] = []
    needles = [q.lower() for q in (request.query, *request.queries) if q]
    for config in configs:
        try:
            tools = manager.list_configured_tools(config, force=request.refresh)
        except Exception as exc:  # noqa: BLE001 - one broken server cannot hide the others
            errors.append({"server": config.name, "error": str(exc)})
            continue
        entries.extend(
            _entry_dict(config.name, tool, include_schemas=request.include_schemas)
            for tool in tools
            if _tool_matches(config, tool, request.tools, needles)
        )
    return entries, errors


def _tool_matches(
    config: McpServerConfig,
    tool: McpToolInfo,
    allowed_tools: list[str],
    needles: list[str],
) -> bool:
    if not server_supports_tool(config, tool.name):
        return False
    if allowed_tools and tool.name not in allowed_tools:
        return False
    if not needles:
        return True
    haystack = f"{config.name} {tool.name} {tool.description}".lower()
    return any(needle in haystack for needle in needles)


def _entry_dict(
    server_name: str, tool: McpToolInfo, *, include_schemas: bool
) -> dict[str, object]:
    entry: dict[str, object] = {
        "server": server_name,
        "name": tool.name,
        "description": tool.description,
        "schema_hash": schema_hash(tool.input_schema),
        "annotations": tool.annotations,
        "effects": "unknown" if tool.annotations is None else "advertised",
    }
    if include_schemas:
        entry["input_schema"] = tool.input_schema
        entry["output_schema"] = tool.output_schema
    return entry


def _slice_catalog(
    entries: list[dict[str, object]],
    catalog_hash: str,
    cursor: str | None,
    limit: int,
) -> tuple[list[dict[str, object]], int]:
    start = 0
    if cursor:
        digest, offset = cursor.split(":", 1)
        if digest != catalog_hash:
            raise ValueError("Catalog changed; restart discovery without a cursor")
        start = int(offset)
        if start < 0 or start > len(entries):
            raise ValueError("Invalid discovery cursor")
    page = entries[start : start + limit]
    return page, start + len(page)


def call(
    manager: McpManager,
    *,
    server: str,
    tool: str,
    arguments: dict[str, object],
    expected_hash: str | None = None,
    cancel_requested: Callable[[], bool] | None = None,
) -> dict[str, object]:
    """Validate the selected schema under the same server lease as dispatch."""
    with manager.server_client(server, tool=tool) as (_config, client):
        selected = next(
            (t for t in client.list_tools(force=bool(expected_hash)) if t.name == tool),
            None,
        )
        if selected is None:
            raise ValueError("Unknown downstream tool")
        if expected_hash and expected_hash != schema_hash(selected.input_schema):
            raise ValueError("Tool schema changed; inspect again")
        from jsonschema import Draft202012Validator

        Draft202012Validator(selected.input_schema).validate(arguments)
        try:
            result = client.call_tool(
                tool, arguments, cancel_requested=cancel_requested
            )
        except Exception as exc:  # noqa: BLE001 - downstream MCP failures become tool results, not crashes
            return {
                "ok": False,
                "status": "unknown",
                "server": server,
                "tool": tool,
                "error": str(exc),
                "retry": "inspect_outcome_before_retry",
            }
        return {
            "ok": not result.get("isError", False),
            "server": server,
            "tool": tool,
            **result,
        }
