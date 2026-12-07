"""Unified allowlist, policy defaults, and MCP descriptors for all exposed tools."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from mcp.types import Tool, ToolAnnotations
from pydantic import BaseModel

from yoke._json import JsonObject
from yoke.agent.tools.apply_patch import ApplyPatchTool
from yoke.agent.tools.base import LocalTool
from yoke.agent.tools.read import ReadTool
from yoke.mcp_server.agent_runs import MCPAgentRunsTool
from yoke.mcp_server.config import MCPServerConfig
from yoke.mcp_server.execution.bridge import ComposePython
from yoke.mcp_server.execution.models import (
    BatchRead,
    DownstreamCall,
    Inspect,
    ResultEnvelope,
    ResultRead,
)
from yoke.mcp_server.execution.processes import ProcessCancel, ProcessRead
from yoke.mcp_server.files import MCPViewImageTool
from yoke.mcp_server.recipes.patch import CheckPatch
from yoke.mcp_server.recipes.workspace import SearchThenRead, WorkspaceSnapshot
from yoke.mcp_server.results.contracts import OUTPUTS
from yoke.mcp_server.skills import MCPSkillTool
from yoke.mcp_server.tools import (
    MCPExecCommandTool,
    MCPFdTool,
    MCPProcessInputTool,
    MCPRipgrepTool,
)
from yoke.mcp_server.transfers.files import ExportFile, ImportFiles, WriteBinary

OutcomeKind = Literal[
    "direct_json", "projected_json", "image", "batch", "process", "process_recipe"
]
BudgetKind = Literal["default", "python", "result", "process_read", "export"]

READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
MUTATION = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)
EXECUTION = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=True,
)


@dataclass(frozen=True, slots=True)
class LocalToolSpec:
    """Direct LocalTool exposed through the MCP adapter."""

    name: str
    title: str
    description: str
    tool_class: type[LocalTool]
    annotations: ToolAnnotations
    outcome_kind: Literal["direct_json", "image", "process"] = "direct_json"
    budget_kind: BudgetKind = "default"
    kind: Literal["local"] = "local"

    def descriptor(self, config: MCPServerConfig) -> Tool:
        schema = self.tool_class.model_json_schema(by_alias=True)
        apply_tool_schema(config, self.name, schema)
        output_model = OUTPUTS.get(self.name)
        return Tool(
            name=self.name,
            title=self.title,
            description=self.description,
            input_schema=schema,
            output_schema=output_model.model_json_schema() if output_model else None,
            annotations=self.annotations,
        )


@dataclass(frozen=True, slots=True)
class ActionToolSpec:
    """Composed execution action handled by ExecutionService."""

    name: str
    description: str
    model: type[BaseModel]
    annotations: ToolAnnotations
    outcome_kind: Literal["projected_json", "batch", "process", "process_recipe"] = (
        "projected_json"
    )
    budget_kind: BudgetKind = "default"
    meta: dict[str, object] | None = None
    kind: Literal["action"] = "action"

    def descriptor(self, config: MCPServerConfig) -> Tool:
        schema = self.model.model_json_schema(by_alias=True)
        apply_tool_schema(config, self.name, schema)
        output_model = OUTPUTS.get(self.name, ResultEnvelope)
        return Tool(
            name=self.name,
            description=self.description,
            input_schema=schema,
            output_schema=output_model.model_json_schema(),
            annotations=self.annotations,
            _meta=self.meta,
        )


ToolSpec = LocalToolSpec | ActionToolSpec

_SPECS: tuple[ToolSpec, ...] = (
    LocalToolSpec(
        "read_file",
        "Read file",
        "Read a UTF-8 text file on the server. Relative paths resolve from "
        "the configured default root; absolute paths are allowed. Use offset "
        "and limit to continue large files.",
        ReadTool,
        READ_ONLY,
    ),
    LocalToolSpec(
        "view_image",
        "View image",
        MCPViewImageTool.description,
        MCPViewImageTool,
        READ_ONLY,
        outcome_kind="image",
    ),
    LocalToolSpec(
        "rg",
        "Ripgrep",
        MCPRipgrepTool.description,
        MCPRipgrepTool,
        READ_ONLY,
    ),
    LocalToolSpec(
        "fd",
        "Find files",
        MCPFdTool.description,
        MCPFdTool,
        READ_ONLY,
    ),
    LocalToolSpec(
        "skill",
        "Load skill",
        MCPSkillTool.description,
        MCPSkillTool,
        READ_ONLY,
    ),
    LocalToolSpec(
        "apply_patch",
        "Apply patch",
        "Create, update, move, or delete files using a Codex-style patch. "
        "Paths follow normal Yoke/server path semantics.",
        ApplyPatchTool,
        MUTATION,
    ),
    LocalToolSpec(
        "command_exec",
        "Execute command",
        "Execute a shell command on the server for builds, tests, Git, "
        "service inspection, package managers, and other terminal tasks. "
        'Use cmd for shell text, for example {"cmd":"pwd"}, or argv for '
        'direct arguments, for example {"argv":["pwd"]}. Provide exactly '
        "one. cmd must be a string, never an array. On INVALID_ARGUMENT, "
        "correct the arguments and retry. No command started; do not report "
        "a permission denial without an actual denial response. "
        "Auto mode uses the host's normal initial completion wait. Background mode "
        "returns immediately. Every started process retains a session ID and opaque output cursor, even "
        "after completion. Use process_read for waiting and remaining output.",
        MCPExecCommandTool,
        EXECUTION,
        outcome_kind="process",
    ),
    ActionToolSpec(
        "python_exec",
        "Run Python with the yoke_mcp helper library. tools.call reaches local reads; tools.mcp uses shared downstream clients. Declare exact downstream effects in managed_calls unless server policy grants a reviewed read. output.emit retains selected data. Auto mode uses the host's normal initial completion wait; background returns immediately. timeout is a separate execution deadline. Every started process retains a session ID and opaque cursor. Use process_read(wait_ms=...) for longer waits or remaining output.",
        ComposePython,
        EXECUTION,
        outcome_kind="process",
        budget_kind="python",
    ),
    LocalToolSpec(
        "process_input",
        "Process input",
        "Send required nonempty chars to a process session, then collect output "
        "for up to wait_ms, default 250 and maximum 5000. Pass the last cursor "
        "unchanged to avoid replaying output. Without a cursor, reads start at the earliest "
        "retained output. Use process_read for observation without input.",
        MCPProcessInputTool,
        EXECUTION,
        outcome_kind="process",
    ),
    LocalToolSpec(
        "agent_runs",
        "Agent runs",
        MCPAgentRunsTool.description,
        MCPAgentRunsTool,
        READ_ONLY,
    ),
    ActionToolSpec(
        "mcp_inspect",
        "Discover downstream tools. Filter by server, exact tools or queries; request complete schemas only for selected tools. Continue with next_cursor. Reuse schema_hash until the contract changes.",
        Inspect,
        READ_ONLY,
    ),
    ActionToolSpec(
        "mcp_call",
        "Call an inspected downstream tool. Pass schema_hash to detect drift; fields selects top-level result fields. May read or write external services.",
        DownstreamCall,
        EXECUTION,
    ),
    ActionToolSpec(
        "batch_read",
        "Read several known files or run independent rg/fd searches in one bounded call. Returns ordered item IDs, individual failures and retained-result handles. No commands or nested batches.",
        BatchRead,
        READ_ONLY,
        outcome_kind="batch",
    ),
    ActionToolSpec(
        "result_read",
        "Read a retained result handle with a repeatable byte cursor or select top-level fields. Handles expire after 15 minutes and belong to this single-user service, not an individual chat.",
        ResultRead,
        READ_ONLY,
        budget_kind="result",
    ),
    ActionToolSpec(
        "process_read",
        "Observe 1..16 unique process sessions without consuming output. Each session takes a session_id and optional opaque cursor copied from its previous result. By default wait for ALL sessions to complete, up to wait_ms. Increase wait_ms for long-running jobs within the advertised host maximum. until=output_or_completion returns on ANY unread output or terminal session. wait_ms=0 takes a snapshot. max_bytes is shared across the batch. Follow each returned cursor while running or has_more_output. Deadlines never kill processes. Use process_input for stdin and process_cancel to terminate.",
        ProcessRead,
        READ_ONLY,
        outcome_kind="process",
        budget_kind="process_read",
    ),
    ActionToolSpec(
        "process_cancel",
        "Terminate an owned process tree and revoke its Python bridge and managed child operations. Safe on retained finished sessions. This is a lifecycle operation and does not create an output cursor; use the last cursor you already have with process_read for final output.",
        ProcessCancel,
        MUTATION,
    ),
    ActionToolSpec(
        "search_then_read",
        "Version 1 recipe: search a pattern and read bounded windows around the first match in each matching file. Selection is mechanical and capped by max_files.",
        SearchThenRead,
        READ_ONLY,
    ),
    ActionToolSpec(
        "workspace_snapshot",
        "Version 1 recipe: collect Git status, AGENTS.md, known paths and optional search excerpts in one call.",
        WorkspaceSnapshot,
        READ_ONLY,
    ),
    ActionToolSpec(
        "check_patch",
        "Version 1 execution recipe: apply an explicitly supplied patch only when all expected file hashes match, then run exact named argv checks. Returns patch outcome, check outcomes and diff. Not a transaction; checks may have side effects.",
        CheckPatch,
        EXECUTION,
        outcome_kind="process_recipe",
    ),
    ActionToolSpec(
        "import_files",
        "Download supplied ChatGPT files to matching destinations. Requires HTTPS download_url and file_id. Create-only by default; expected_sha256 explicitly permits replacing that version. Optional sha256 verifies bytes. No URL or file contents are echoed.",
        ImportFiles,
        EXECUTION,
        meta={"openai/fileParams": ["files"]},
    ),
    ActionToolSpec(
        "write_binary_file",
        "Binary-transfer fallback for clients without file parameters. Send at most 2 MiB decoded bytes per chunk; continue using transfer_id and next_offset, then final=true. Matching retries are safe. At most 64 MiB per file. Create-only unless expected_sha256 is supplied.",
        WriteBinary,
        MUTATION,
    ),
    ActionToolSpec(
        "export_file",
        "Export exact local bytes as bounded base64 pages for programmatic clients. Pin expected_sha256 on later pages. This does not automatically create a ChatGPT attachment; do not manually copy large base64 through the model.",
        ExportFile,
        READ_ONLY,
        budget_kind="export",
    ),
)

TOOL_REGISTRY: dict[str, ToolSpec] = {spec.name: spec for spec in _SPECS}
LOCAL_TOOLS: dict[str, LocalToolSpec] = {
    spec.name: spec for spec in _SPECS if isinstance(spec, LocalToolSpec)
}
ACTION_TOOLS: dict[str, ActionToolSpec] = {
    spec.name: spec for spec in _SPECS if isinstance(spec, ActionToolSpec)
}


def tool_defaults(config: MCPServerConfig, name: str) -> JsonObject:
    """Return runtime-configured default arguments for one tool."""
    values: JsonObject = {}
    if name in {"command_exec", "python_exec", "process_input"}:
        values["max_output_tokens"] = config.max_output_tokens
    if name == "command_exec":
        values["login"] = False
    if name == "python_exec":
        values["timeout"] = config.python_timeout
    if name == "process_read":
        values["wait_ms"] = min(60_000, config.max_remote_wait_ms)
    return values


def apply_tool_arguments(
    config: MCPServerConfig, name: str, supplied: dict[str, object]
) -> dict[str, object]:
    """Merge runtime defaults and clamp remote wait caps before validation."""
    values = {**tool_defaults(config, name), **supplied}
    if name == "process_read":
        wait = values.get("wait_ms")
        if isinstance(wait, int) and not isinstance(wait, bool):
            values["wait_ms"] = min(wait, config.max_remote_wait_ms)
    return values


def apply_tool_schema(config: MCPServerConfig, name: str, schema: JsonObject) -> None:
    """Annotate a tool JSON schema with configured defaults and wait caps."""
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return
    for key, default in tool_defaults(config, name).items():
        field = properties.get(key)
        if isinstance(field, dict):
            field["default"] = default
    if name != "process_read":
        return
    wait = properties.get("wait_ms")
    if isinstance(wait, dict):
        wait["maximum"] = config.max_remote_wait_ms
        variants = wait.get("anyOf")
        for variant in variants if isinstance(variants, list) else []:
            if isinstance(variant, dict) and variant.get("type") == "integer":
                variant["maximum"] = config.max_remote_wait_ms


def tool_budget(
    config: MCPServerConfig,
    budget_kind: BudgetKind,
    arguments: dict[str, object],
) -> int:
    """Select the bounded response wire budget for one tool invocation."""
    match budget_kind:
        case "result":
            return 150_000
        case "process_read":
            return 400_000
        case "export":
            return 3 * 1024 * 1024
        case "python":
            raw = arguments.get("max_output_tokens")
            tokens = (
                raw
                if isinstance(raw, int) and not isinstance(raw, bool)
                else config.max_output_tokens
            )
            return min(64_000, tokens * 4)
        case "default":
            raw = arguments.get("max_output_tokens")
            if isinstance(raw, int) and not isinstance(raw, bool):
                return min(64_000, raw * 4)
            return 32_000
