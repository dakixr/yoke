"""Canonical lazy registry for Yoke's built-in providers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from yoke.ai.providers.base import Provider, ProviderModelInfo
from yoke.ai.providers.plugins import ProviderPluginContext

BUILTIN_PROVIDER_NAMES = ("codex", "opencode-go", "zai")

type ProviderFactory = Callable[[ProviderPluginContext], Provider]
type ModelLister = Callable[[ProviderPluginContext], list[ProviderModelInfo]]


def build_registered_provider(
    provider_name: str,
    *,
    model: str | None,
    reasoning_effort: str | None,
    session_id: str | None,
    env: Mapping[str, str],
    home: Path,
) -> Provider:
    """Construct one built-in provider from its lazily imported factory."""
    entry = _load_entry(provider_name)
    if entry is None:
        raise ValueError(f"Unsupported built-in provider {provider_name!r}.")
    factory, _lister = entry
    return factory(
        _provider_context(
            provider_name,
            model=model,
            reasoning_effort=reasoning_effort,
            session_id=session_id,
            env=env,
            home=home,
        )
    )


def list_registered_models(
    provider_name: str,
    *,
    model: str | None,
    reasoning_effort: str | None,
    env: Mapping[str, str],
    home: Path,
) -> list[ProviderModelInfo] | None:
    """Return copied model metadata for one built-in provider."""
    entry = _load_entry(provider_name)
    if entry is None:
        return None
    _factory, lister = entry
    return [
        item.model_copy(deep=True)
        for item in lister(
            _provider_context(
                provider_name,
                model=model,
                reasoning_effort=reasoning_effort,
                env=env,
                home=home,
            )
        )
    ]


def _provider_context(
    provider_name: str,
    *,
    model: str | None,
    reasoning_effort: str | None,
    session_id: str | None = None,
    env: Mapping[str, str],
    home: Path,
) -> ProviderPluginContext:
    return ProviderPluginContext(
        name=provider_name,
        home=home.resolve(),
        model=model,
        reasoning_effort=reasoning_effort,
        session_id=session_id,
        env=env,
    )


def _load_entry(provider_name: str) -> tuple[ProviderFactory, ModelLister] | None:
    """Import one built-in provider package only when it is requested."""
    match provider_name:
        case "codex":
            from yoke.ai.providers.codex.websocket import provider as codex

            return codex.register_provider, codex.list_provider_models
        case "opencode-go":
            from yoke.ai.providers import opencode_go

            return opencode_go.register_provider, opencode_go.list_provider_models
        case "zai":
            from yoke.ai.providers import zai

            return zai.register_provider, zai.list_provider_models
        case _:
            return None
