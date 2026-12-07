"""Typed ACP bridge state shared by lifecycle and turn handlers."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import NotRequired, TypedDict


class ModelEntry(TypedDict):
    id: str
    name: str
    provider: NotRequired[str]
    reasoningEfforts: list[str]
    defaultReasoningEffort: str | None
    images: bool
    contextWindowTokens: NotRequired[int | None]


type ModelCatalog = dict[str, ModelEntry]
type SessionUpdate = dict[str, object]


@dataclass(slots=True)
class AcpSession:
    model: str
    effort: str | None


@dataclass(slots=True)
class ActiveTurn:
    cancel: bool
    wake: asyncio.Event
    done: asyncio.Event
    task: asyncio.Task[object] | None
    input_id: str | None = None
    phase: str = "submitting"
    input_revision: int = -1
