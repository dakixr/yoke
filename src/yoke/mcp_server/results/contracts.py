"""Published output schemas and discriminated ToolOutcome types."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
)

from yoke.agent.tools.processes.cursor import CURSOR_LENGTH, CURSOR_PATTERN
from yoke.mcp_server.agent_runs import AgentRunsOutput
from yoke.mcp_server.execution.models import ResultEnvelope


class ItemOutcome(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    status: Literal["ok", "error", "skipped", "cancelled", "unknown"]
    data: dict[str, object] | None = None
    error: str | None = None


class BatchOutput(ResultEnvelope):
    run_id: str
    items: list[ItemOutcome]
    operations: int
    elapsed_ms: int


class RetainedOutput(ResultEnvelope):
    result_ref: str
    content: str
    cursor: int
    next_cursor: int | None
    bytes: int
    complete: bool


class ExecutionOutput(ResultEnvelope):
    output: str | None = None
    session_id: int | None = None
    exit_code: int | None = None
    running: bool | None = None
    timed_out: bool | None = None
    input_written: bool | None = None
    input_bytes_written: int | None = None
    elapsed_seconds: float | None = None
    cursor: str | None = Field(
        default=None,
        min_length=CURSOR_LENGTH,
        max_length=CURSOR_LENGTH,
        pattern=CURSOR_PATTERN,
    )
    has_more_output: bool | None = None
    gap: bool | None = None
    reason: (
        Literal["completed", "output", "deadline", "snapshot", "error", "cancelled"]
        | None
    ) = None
    next_tool: str | None = None
    status: str | None = None
    error: str | None = None


class ProcessOutput(ResultEnvelope):
    reason: Literal["completed", "output", "deadline", "snapshot", "error", "cancelled"]
    items: list[ExecutionOutput]


class ProcessCancelOutput(ResultEnvelope):
    session_id: int | None = None
    status: str | None = None
    running: bool | None = None
    exit_code: int | None = None
    timed_out: bool = False


class ProcessPageItem(BaseModel):
    """Strict structural contract for a single non-truncatable process output page."""

    model_config = ConfigDict(extra="allow", strict=True)

    session_id: StrictInt
    cursor: StrictStr = Field(
        min_length=CURSOR_LENGTH,
        max_length=CURSOR_LENGTH,
        pattern=CURSOR_PATTERN,
    )
    output: StrictStr
    running: StrictBool
    exit_code: StrictInt | None
    has_more_output: StrictBool
    gap: StrictBool


def is_process_page(payload: dict[str, object]) -> bool:
    """Return whether a process tool payload contains at least one valid process page."""
    if _is_valid_page_item(payload):
        return True
    items = payload.get("items")
    return isinstance(items, list) and any(
        isinstance(item, dict) and _is_valid_page_item(item) for item in items
    )


def _is_valid_page_item(value: object) -> bool:
    try:
        ProcessPageItem.model_validate(value)
    except ValidationError:
        return False
    return True


type OutcomeKind = Literal[
    "direct_json", "image", "projected_json", "batch", "process", "process_recipe"
]
"""How a tool's raw result is classified before MCP encoding."""


@dataclass(frozen=True, slots=True)
class DirectJsonOutcome:
    payload: dict[str, object]
    kind: Literal["direct_json"] = "direct_json"


@dataclass(frozen=True, slots=True)
class ImageOutcome:
    payload: dict[str, object]
    kind: Literal["image"] = "image"


@dataclass(frozen=True, slots=True)
class ProjectedJsonOutcome:
    payload: dict[str, object]
    budget: int = 32_000
    legacy_text: bool = False
    kind: Literal["projected_json"] = "projected_json"


@dataclass(frozen=True, slots=True)
class BatchOutcome:
    payload: dict[str, object]
    budget: int = 32_000
    legacy_text: bool = False
    kind: Literal["batch"] = "batch"


@dataclass(frozen=True, slots=True)
class ProcessPageOutcome:
    payload: dict[str, object]
    kind: Literal["process_page"] = "process_page"


@dataclass(frozen=True, slots=True)
class ProcessErrorOutcome:
    payload: dict[str, object]
    budget: int = 32_000
    kind: Literal["process_error"] = "process_error"


@dataclass(frozen=True, slots=True)
class ProcessRecipeOutcome:
    report: dict[str, object]
    execution: dict[str, object]
    budget: int = 32_000
    kind: Literal["process_recipe"] = "process_recipe"


ToolOutcome = (
    DirectJsonOutcome
    | ImageOutcome
    | ProjectedJsonOutcome
    | BatchOutcome
    | ProcessPageOutcome
    | ProcessErrorOutcome
    | ProcessRecipeOutcome
)

OUTPUTS: dict[str, type[BaseModel]] = {
    "batch_read": BatchOutput,
    "result_read": RetainedOutput,
    "process_read": ProcessOutput,
    "command_exec": ExecutionOutput,
    "python_exec": ExecutionOutput,
    "process_input": ExecutionOutput,
    "process_cancel": ProcessCancelOutput,
    "agent_runs": AgentRunsOutput,
}
