"""Translate between MCP requests and the unified Yoke tool surface."""

from __future__ import annotations

import threading
from typing import assert_never

from mcp.types import CallToolResult, Tool
from pydantic import ValidationError

from yoke._version import __version__
from yoke.mcp.manager import McpManager
from yoke.mcp_server.config import MCPServerConfig
from yoke.mcp_server.diagnostics import CallDiagnostics
from yoke.mcp_server.execution.service import ExecutionService
from yoke.mcp_server.process_runtime import ProcessRuntime
from yoke.mcp_server.registry import (
    TOOL_REGISTRY,
    ActionToolSpec,
    LocalToolSpec,
    apply_tool_arguments,
    tool_budget,
)
from yoke.mcp_server.results.contracts import OutcomeKind
from yoke.mcp_server.results.encoding import (
    classify_outcome,
    encode_json_result,
    encode_outcome,
)


class ToolAdapter:
    """Advertise and execute the fixed Yoke MCP tool surface."""

    def __init__(
        self,
        config: MCPServerConfig,
        runtime: ProcessRuntime,
        downstream_manager: McpManager,
    ) -> None:
        self.config = config
        self.runtime = runtime
        self.downstream_manager = downstream_manager
        self.execution = ExecutionService(config, runtime, downstream_manager)

    def list_tools(self) -> list[Tool]:
        """Return client-compatible schemas with stable external tool names."""
        tools = [spec.descriptor(self.config) for spec in TOOL_REGISTRY.values()]
        tools.extend(
            wrapper.descriptor() for wrapper in self.execution.wrappers.values()
        )
        return tools

    async def call_tool(
        self, name: str, arguments: dict[str, object] | None
    ) -> CallToolResult:
        """Validate, bind, execute, and encode one tool call."""
        known = name in TOOL_REGISTRY or name in self.execution.wrappers
        call = CallDiagnostics(name if known else "<unknown>", arguments or {})
        try:
            response = await self._call_tool(name, arguments or {}, call)
        except ValidationError as exc:
            response = _handle_validation_error(call, exc)
        except Exception as exc:  # noqa: BLE001 - tool failures become MCP error results, not server crashes
            response = _handle_execution_error(call, exc)
        except BaseException:
            call.ok = False
            call.outcome = "interrupted"
            raise
        finally:
            call.finish()
        response.meta = {
            **(response.meta or {}),
            "yoke/request_id": call.request_id,
            "yoke/version": __version__,
        }
        return response

    async def _call_tool(
        self, name: str, arguments: dict[str, object], call: CallDiagnostics
    ) -> CallToolResult:
        if name in self.execution.wrappers:
            return await self._call_wrapper(name, arguments, call)
        spec = TOOL_REGISTRY.get(name)
        if spec is None:
            call.stage = "tool_lookup"
            return encode_json_result(
                call.error("UNKNOWN_TOOL", f"Unknown tool: {name}")
            )
        match spec:
            case ActionToolSpec():
                return await self._call_action(spec, arguments, call)
            case LocalToolSpec():
                return await self._call_local(spec, arguments, call)
            case _ as unreachable:
                assert_never(unreachable)

    async def _call_wrapper(
        self, name: str, arguments: dict[str, object], call: CallDiagnostics
    ) -> CallToolResult:
        call.begin_execution()
        result = await self.execution.dispatch(name, arguments)
        return self._encode(
            result,
            call,
            "projected_json",
            tool_budget(self.config, "default", arguments),
        )

    async def _call_action(
        self, spec: ActionToolSpec, arguments: dict[str, object], call: CallDiagnostics
    ) -> CallToolResult:
        validated = self.execution.validate_arguments(spec.name, arguments)
        call.begin_execution()
        result = await self.execution.dispatch(
            spec.name, arguments, validated=validated
        )
        return self._encode(
            result,
            call,
            spec.outcome_kind,
            tool_budget(self.config, spec.budget_kind, arguments),
        )

    async def _call_local(
        self, spec: LocalToolSpec, arguments: dict[str, object], call: CallDiagnostics
    ) -> CallToolResult:
        parsed_arguments = apply_tool_arguments(self.config, spec.name, arguments)
        cancelled = threading.Event()
        tool = spec.tool_class.bind(
            root=self.config.root,
            command_process_manager=self.runtime.manager,
            skill_dirs=self.config.skill_dirs,
            cancel_requested=cancelled.is_set,
            default_exec_wait_ms=min(
                self.config.default_yield_ms, self.config.max_remote_wait_ms
            ),
        ).parse_arguments(parsed_arguments)
        call.begin_execution()
        try:
            result = await self.runtime.execute(spec.name, tool, cancel=cancelled)
        except BaseException:
            cancelled.set()
            raise
        return self._encode(
            result,
            call,
            spec.outcome_kind,
            tool_budget(self.config, spec.budget_kind, parsed_arguments),
        )

    def _encode(
        self,
        result: dict[str, object],
        call: CallDiagnostics,
        kind: OutcomeKind,
        budget: int,
    ) -> CallToolResult:
        call.observe(result)
        call.stage = "result_encoding"
        outcome = classify_outcome(
            result,
            outcome_kind=kind,
            budget=budget,
            legacy_text=self.config.legacy_result_text,
        )
        encoded = encode_outcome(outcome, self.execution.store)
        call.stage = "complete" if call.ok else "execution"
        return encoded


def _handle_validation_error(
    call: CallDiagnostics, exc: ValidationError
) -> CallToolResult:
    if call.stage == "input_validation":
        return encode_json_result(call.invalid_arguments(exc))
    call.exception_type = type(exc).__name__
    return encode_json_result(
        call.error(
            "TOOL_EXECUTION_ERROR",
            "Tool raised a validation error after dispatch.",
        )
    )


def _handle_execution_error(call: CallDiagnostics, exc: Exception) -> CallToolResult:
    call.exception_type = type(exc).__name__
    code = "TOOL_EXECUTION_ERROR"
    message = str(exc)
    if call.stage == "result_encoding":
        code = "INVALID_TOOL_RESULT"
        message = f"Invalid internal tool result: {message}"
    elif isinstance(exc, PermissionError):
        code = "OS_PERMISSION_DENIED"
    return encode_json_result(call.error(code, message))
