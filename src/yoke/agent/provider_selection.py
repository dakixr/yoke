"""Provider and model selection shared by CLI and HTTP runtimes."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import override

from yoke.agent.budget import rebind_context_manager_budget
from yoke.agent.loop.agent import RuntimeAgent
from yoke.agent.models import Message
from yoke.agent.provider_transition import prepare_context_for_provider
from yoke.ai.providers.base import (
    ModelCatalogProvider,
    Provider,
    ProviderDefaults,
    ProviderModelInfo,
    provider_identity,
)
from yoke.ai.providers.model_selection import compatible_reasoning_effort_for_model
from yoke.ai.providers.plugin_adapter import PluginProvider, provider_backend
from yoke.ai.providers.resolution import build_provider


@dataclass(slots=True, frozen=True)
class ProviderSessionState:
    """Persistable provider and model state for one session."""

    provider_name: str | None = None
    model_id: str | None = None
    reasoning_effort: str | None = None
    context_window_tokens: int | None = None


class TargetModelProvider(ProviderDefaults):
    """Lightweight provider metadata for pre-switch budget checks."""

    def __init__(self, *, provider_name: str, model_info: ProviderModelInfo) -> None:
        self.provider_name = provider_name
        self.model_info = model_info

    def complete(
        self, messages: list[Message], tools: list[dict[str, object]]
    ) -> Message:
        """Reject completions; this provider only describes a target model."""
        del messages, tools
        raise RuntimeError("A target model description cannot complete requests.")

    def list_models(self) -> list[ProviderModelInfo]:
        """Return the target model."""
        return [self.model_info]

    @override
    def current_model_id(self) -> str | None:
        return self.model_info.id

    @override
    def current_model_info(self) -> ProviderModelInfo | None:
        return self.model_info

    def set_model(self, model_id: str, *, reasoning_effort: str | None = None) -> None:
        del reasoning_effort
        if model_id != self.model_info.id:
            raise ValueError(f"Unknown model {model_id!r}.")


def provider_session_state_from_values(
    *,
    provider_name: str | None = None,
    model_id: str | None = None,
    reasoning_effort: str | None = None,
    context_window_tokens: int | None = None,
) -> ProviderSessionState:
    """Build a normalized provider session state from persisted values."""
    return ProviderSessionState(
        provider_name=(
            provider_name.strip().lower()
            if isinstance(provider_name, str) and provider_name.strip()
            else None
        ),
        model_id=(
            model_id.strip() if isinstance(model_id, str) and model_id.strip() else None
        ),
        reasoning_effort=(
            reasoning_effort.strip().lower()
            if isinstance(reasoning_effort, str) and reasoning_effort.strip()
            else None
        ),
        context_window_tokens=context_window_tokens,
    )


def capture_provider_session_state(provider: Provider) -> ProviderSessionState:
    """Capture the active provider and model snapshot."""
    identity = provider_identity(provider)
    if isinstance(provider, PluginProvider):
        provider_name = provider.registration_name
    else:
        provider_name = (
            identity.name if identity.name != "unknown" else type(provider).__name__
        )
    reasoning_effort = identity.reasoning_effort
    return provider_session_state_from_values(
        provider_name=provider_name,
        model_id=identity.model,
        reasoning_effort=reasoning_effort,
        context_window_tokens=_provider_context_window_tokens(provider),
    )


def set_agent_model(
    agent: RuntimeAgent,
    *,
    model_id: str,
    reasoning_effort: str | None = None,
) -> ProviderSessionState:
    """Switch the active model on the current provider."""
    provider = agent.provider
    if not isinstance(provider, ModelCatalogProvider):
        raise ValueError("The current provider does not support model switching.")
    target_provider = _target_provider_for_model(provider, model_id=model_id)
    transition = prepare_context_for_provider(agent, target_provider=target_provider)
    source_model_id = provider.current_model_id()
    source_effort = provider_identity(provider).reasoning_effort
    resolved_effort = compatible_reasoning_effort_for_model(
        target_provider.model_info,
        reasoning_effort,
    )
    try:
        provider.set_model(model_id, reasoning_effort=resolved_effort)
    except Exception:
        with suppress(Exception):
            if source_model_id is not None:
                provider.set_model(source_model_id, reasoning_effort=source_effort)
        if transition is not None:
            transition.rollback()
        raise
    rebind_context_manager_budget(agent.context_manager, provider=provider)
    return capture_provider_session_state(agent.provider)


def switch_agent_provider_model(
    agent: RuntimeAgent,
    *,
    provider_name: str,
    model_id: str,
    reasoning_effort: str | None = None,
    session_id: str | None = None,
    home: Path | None = None,
    retire_previous: Callable[[Provider], None] | None = None,
) -> ProviderSessionState:
    """Switch provider and model while preserving the current conversation."""
    normalized_provider = provider_name.strip().lower()
    normalized_model = model_id.strip()
    if not normalized_provider or not normalized_model:
        raise ValueError("Provider and model must be non-empty.")
    if _current_provider_name(agent.provider) == normalized_provider:
        return set_agent_model(
            agent,
            model_id=normalized_model,
            reasoning_effort=reasoning_effort,
        )
    qualified = f"{normalized_provider}:{normalized_model}"
    if reasoning_effort:
        qualified = f"{qualified}:{reasoning_effort.strip().lower()}"
    target_provider = build_provider(
        qualified,
        session_id=session_id,
        home=home or Path.home(),
    )
    previous_provider = agent.provider
    same_backend = provider_backend(previous_provider) is provider_backend(
        target_provider
    )
    transition = None
    try:
        transition = prepare_context_for_provider(
            agent,
            target_provider=target_provider,
        )
        agent.provider = target_provider
        rebind_context_manager_budget(agent.context_manager, provider=target_provider)
    except Exception:
        agent.provider = previous_provider
        if transition is not None:
            with suppress(Exception):
                transition.rollback()
        else:
            with suppress(Exception):
                rebind_context_manager_budget(
                    agent.context_manager,
                    provider=previous_provider,
                )
        if not same_backend:
            with suppress(Exception):
                target_provider.close()
        raise
    if not same_backend:
        if retire_previous is not None:
            retire_previous(previous_provider)
        else:
            with suppress(Exception):
                previous_provider.close()
    return capture_provider_session_state(agent.provider)


def _provider_context_window_tokens(provider: Provider) -> int | None:
    if not isinstance(provider, ModelCatalogProvider):
        return None
    model_info = provider.current_model_info()
    return model_info.context_window_tokens if model_info is not None else None


def _current_provider_name(provider: Provider) -> str | None:
    if isinstance(provider, PluginProvider):
        return provider.registration_name
    provider_name = provider_identity(provider).name
    return provider_name.strip().lower() or None


def _target_provider_for_model(
    provider: ModelCatalogProvider,
    *,
    model_id: str,
) -> TargetModelProvider:
    models = provider.list_models()
    for model_info in models:
        if model_info.id == model_id:
            return TargetModelProvider(
                provider_name=provider.provider_name,
                model_info=model_info,
            )
    available = ", ".join(sorted(model.id for model in models))
    raise ValueError(f"Unknown model {model_id!r}. Available: {available}.")
