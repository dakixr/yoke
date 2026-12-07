"""Advertise every model's reasoning efforts through ACP session model state."""

from __future__ import annotations

from acp import schema as s
from pydantic import BaseModel, ConfigDict, Field

from yoke.acp.state import AcpSession, ModelCatalog


class AvailableModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    model_id: str = Field(serialization_alias="modelId")
    name: str
    field_meta: dict[str, object] = Field(serialization_alias="_meta")


class ModelState(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    current_model_id: str = Field(serialization_alias="currentModelId")
    available_models: list[AvailableModel] = Field(
        serialization_alias="availableModels"
    )


class NewSessionResponse(s.NewSessionResponse):
    models: ModelState | None = None


class LoadSessionResponse(s.LoadSessionResponse):
    models: ModelState | None = None


class ResumeSessionResponse(s.ResumeSessionResponse):
    models: ModelState | None = None


class ForkSessionResponse(s.ForkSessionResponse):
    models: ModelState | None = None


def _model_meta(efforts: list[str], current: str | None) -> dict[str, object]:
    if not efforts:
        return {"supportsReasoningEffort": False}
    return {
        "reasoningEfforts": [{"value": e, "label": e} for e in efforts],
        "reasoningEffort": current,
    }


def model_state(catalog: ModelCatalog, selection: AcpSession) -> ModelState:
    """Return ACP session model state with per-model reasoning metadata."""
    available = [
        AvailableModel(
            model_id=model["id"],
            name=model["name"],
            field_meta=_model_meta(
                model["reasoningEfforts"],
                selection.effort
                if model["id"] == selection.model
                else model["defaultReasoningEffort"],
            ),
        )
        for model in catalog.values()
    ]
    return ModelState(current_model_id=selection.model, available_models=available)
