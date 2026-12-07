"""Explicit attribution context and subprocess lineage for provider usage metrics."""

from __future__ import annotations

import os
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from typing import Literal

ROOT_SESSION_ENV = "YOKE_ROOT_SESSION_ID"
PARENT_RUN_ENV = "YOKE_PARENT_RUN_ID"

type UsageSurface = Literal["cli", "web", "acp", "http", "sdk"]
type SdkOperation = Literal["complete", "agent", "run_many"]
type UsageCallKind = Literal[
    "direct_completion",
    "model_iteration",
    "structured_output_retry",
    "compaction_summary",
    "branch_summary",
    "overflow_retry",
    "session_title",
]


@dataclass(frozen=True, slots=True)
class UsageMetricContext:
    """Attribution inherited by provider calls in the current execution flow."""

    surface: UsageSurface | None = None
    session_id: str | None = None
    session_title: str | None = None
    sdk_operation: SdkOperation | None = None
    sdk_run_id: str | None = None
    root_session_id: str | None = None
    parent_run_id: str | None = None
    call_kind: UsageCallKind | None = None

    def record_fields(self) -> dict[str, str]:
        """Return non-empty context fields for one metric record."""
        return {
            key: value
            for key, value in asdict(self).items()
            if isinstance(value, str) and value
        }


@dataclass(frozen=True, slots=True)
class UsageAttribution:
    """Resolved lineage, independent of provider prompts and conversation state."""

    root_session_id: str | None = None
    parent_run_id: str | None = None


_USAGE_METRIC_CONTEXT: ContextVar[UsageMetricContext | None] = ContextVar(
    "yoke_usage_metric_context",
    default=None,
)


def current_usage_metric_context() -> UsageMetricContext:
    """Return attribution for the current task or thread."""
    return _USAGE_METRIC_CONTEXT.get() or UsageMetricContext()


@contextmanager
def bind_usage_metric_context(context: UsageMetricContext) -> Generator[None]:
    """Carry only accounting context into a tool worker thread."""
    token = _USAGE_METRIC_CONTEXT.set(context)
    try:
        yield
    finally:
        _USAGE_METRIC_CONTEXT.reset(token)


@contextmanager
def usage_metric_context(
    *,
    surface: UsageSurface | None = None,
    session_id: str | None = None,
    session_title: str | None = None,
    sdk_operation: SdkOperation | None = None,
    sdk_run_id: str | None = None,
    root_session_id: str | None = None,
    parent_run_id: str | None = None,
    call_kind: UsageCallKind | None = None,
) -> Generator[UsageMetricContext]:
    """Start a surface scope or merge details into the current scope."""
    current = (
        UsageMetricContext() if surface is not None else current_usage_metric_context()
    )
    updates = {
        key: value
        for key, value in {
            "surface": surface,
            "session_id": session_id,
            "session_title": session_title,
            "sdk_operation": sdk_operation,
            "sdk_run_id": sdk_run_id,
            "root_session_id": root_session_id,
            "parent_run_id": parent_run_id,
            "call_kind": call_kind,
        }.items()
        if value is not None
    }
    active = replace(current, **updates)
    token = _USAGE_METRIC_CONTEXT.set(active)
    try:
        yield active
    finally:
        _USAGE_METRIC_CONTEXT.reset(token)


def resolve_usage_attribution(
    *,
    root_session_id: str | None = None,
    parent_run_id: str | None = None,
    inherit: bool = True,
) -> UsageAttribution:
    """Resolve explicit values over active execution context over environment."""
    if inherit:
        current = current_usage_metric_context()
        if root_session_id is None:
            root_session_id = (
                (current.root_session_id or current.session_id)
                if current.surface is not None
                else os.environ.get(ROOT_SESSION_ENV)
            )
        if parent_run_id is None:
            parent_run_id = (
                (current.sdk_run_id or current.parent_run_id)
                if current.surface is not None
                else os.environ.get(PARENT_RUN_ENV)
            )
    return UsageAttribution(root_session_id or None, parent_run_id or None)


def attribute_subprocess_environment(env: dict[str, str]) -> None:
    """Project the active owner onto a copied child environment, never os.environ."""
    current = current_usage_metric_context()
    if current.surface is None:
        return
    for key, value in (
        (ROOT_SESSION_ENV, current.root_session_id or current.session_id),
        (PARENT_RUN_ENV, current.sdk_run_id),
    ):
        if value:
            env[key] = value
        else:
            env.pop(key, None)
