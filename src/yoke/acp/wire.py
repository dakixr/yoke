"""Typed Pydantic models for native Yoke HTTP responses consumed by ACP."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from yoke.http.models.common import to_camel


class WireModel(BaseModel):
    """Tolerant camelCase wire model for native HTTP payloads."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="ignore"
    )


class DrainStatus(WireModel):
    drained: bool = False
    active_workers: int = -1


class WaitStatus(WireModel):
    state: str = ""
    error: str | None = None


class SkillRecord(WireModel):
    name: str
    description: str
    source_path: str


class ProviderRecord(WireModel):
    id: str
    ready: bool = False
    current_model: str | None = None
    current_reasoning_effort: str | None = None


class SelectionRecord(WireModel):
    provider: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None


class ProviderListEnvelope(WireModel):
    data: list[ProviderRecord] = Field(default_factory=list)
    default_selection: SelectionRecord | None = None


class ModelCapabilities(WireModel):
    images: bool = False


class ModelRecord(WireModel):
    id: str
    provider: str
    name: str
    reasoning_efforts: list[str] = Field(default_factory=list)
    default_reasoning_effort: str | None = None
    capabilities: ModelCapabilities = Field(default_factory=ModelCapabilities)
    context_window_tokens: int | None = None


class LocationRecord(WireModel):
    directory: str = ""


class SessionTimeRecord(WireModel):
    updated: str | None = None


class SessionRecord(WireModel):
    id: str = ""
    title: str | None = None
    archived_at: str | None = None
    location: LocationRecord = Field(default_factory=LocationRecord)
    time: SessionTimeRecord = Field(default_factory=SessionTimeRecord)
    selection: SelectionRecord = Field(default_factory=SelectionRecord)
    context_usage: dict[str, object] | None = None


class CursorRecord(WireModel):
    next: str | None = None


class SessionListEnvelope(WireModel):
    data: list[SessionRecord] = Field(default_factory=list)
    cursor: CursorRecord = Field(default_factory=CursorRecord)


class InputRecord(WireModel):
    id: str = ""
    phase: str = ""
    outcome: str | None = None
    pause_cause: str | None = None
    input_revision: int | None = None


class InputSnapshot(WireModel):
    input_revision: int = 0
    inputs: list[InputRecord] = Field(default_factory=list)


class AdmissionReceipt(WireModel):
    id: str = ""
    phase: str = ""
    admitted_seq: int | None = None


class DurableMeta(WireModel):
    seq: int = 0


class HistoryEvent(WireModel):
    type: str = ""
    durable: DurableMeta = Field(default_factory=DurableMeta)
    data: dict[str, object] = Field(default_factory=dict)


class HistoryPage(WireModel):
    data: list[HistoryEvent] = Field(default_factory=list)
    has_more: bool = False


class UploadRecord(WireModel):
    uri: str
    name: str
    mime: str


class ProcessOutputRecord(WireModel):
    tail: str = ""


class ProcessRecord(WireModel):
    process_id: str = ""
    session_id: str = ""
    runtime_session_id: int = -1
    command: str = ""
    status: str = ""
    exit_code: int | None = None
    elapsed_ms: int = 0
    output: ProcessOutputRecord = Field(default_factory=ProcessOutputRecord)


class ToolCallInfo(WireModel):
    id: str = ""
    tool_name: str = ""
    status: str = ""
    arguments: dict[str, object] = Field(default_factory=dict)
    result: object = None
