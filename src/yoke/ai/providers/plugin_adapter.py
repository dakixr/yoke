"""Present third-party provider plugin objects as full providers.

Plugins may return any object with ``complete(messages, tools)``. This module
is the one place that inspects such an object; the rest of Yoke sees a typed
``Provider``.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from types import MethodType
from typing import Protocol, Self, override

from yoke.agent.models import Message
from yoke.ai.providers.base import (
    BaseProvider,
    CancellableProvider,
    ImageGenerator,
    ModelCatalogProvider,
    Provider,
    ProviderDefaults,
    ProviderIdentity,
    ProviderModelInfo,
)
from yoke.ai.providers.model_selection import (
    CatalogSelection,
    cloned_model_catalog,
    select_catalog_model,
)


class InvalidPluginProviderError(TypeError):
    """A plugin factory returned an object without ``complete()``."""


class ModelCatalog(Protocol):
    """Model selection a plugin provider supports."""

    def list_models(self) -> list[ProviderModelInfo]: ...

    def current_model_id(self) -> str | None: ...

    def current_model_info(self) -> ProviderModelInfo | None: ...

    def set_model(
        self, model_id: str, *, reasoning_effort: str | None = None
    ) -> None: ...


def adapt_plugin_provider(
    provider: object,
    *,
    name: str,
    load_catalog: Callable[[], list[ProviderModelInfo]] | None = None,
) -> Provider:
    """Return a full provider for a plugin factory result.

    Objects that already implement every ``Provider`` member, including
    built-ins and ``ProviderDefaults`` subclasses, are returned unchanged
    unless they lack a model catalog and the plugin supplies one through
    ``load_catalog`` (its ``list_provider_models``). Other objects are wrapped
    and select models from their own catalog when they have one.
    """
    if isinstance(provider, ModelCatalogProvider) and (
        load_catalog is None or not _inherits_model_metadata_defaults(provider)
    ):
        if isinstance(provider, Provider):
            return provider
        return CatalogPluginProvider(provider, name=name, catalog=provider)
    if load_catalog is not None:
        return CatalogPluginProvider(
            provider,
            name=name,
            catalog=_StaticCatalog(provider, name=name, models=load_catalog()),
        )
    if isinstance(provider, Provider):
        return provider
    return PluginProvider(provider, name=name)


def _inherits_model_metadata_defaults(provider: ModelCatalogProvider) -> bool:
    """Distinguish a plugin's catalog metadata hooks from provider defaults."""
    defaults = (
        ProviderDefaults.current_model_info,
        ProviderDefaults.current_model_id,
        BaseProvider.current_model_id,
    )
    return any(
        isinstance(method, MethodType) and method.__func__ in defaults
        for method in (provider.current_model_info, provider.current_model_id)
    )


def provider_backend(provider: Provider) -> object:
    """Return the instance whose request state and lifetime the provider uses."""
    backend: object = provider
    while isinstance(backend, PluginProvider):
        backend = backend.wrapped
    return backend


class PluginProvider:
    """A plugin's provider object behind the full ``Provider`` protocol."""

    def __init__(self, wrapped: object, *, name: str) -> None:
        _completion_method(wrapped)
        self.wrapped = wrapped
        self.registration_name = name

    @property
    def provider_name(self) -> str:
        """Read the wrapped provider's current name for attribution."""
        return provider_config_text(self.wrapped, "provider_name") or ""

    def complete(
        self, messages: list[Message], tools: list[dict[str, object]]
    ) -> Message:
        """Forward one completion to the plugin."""
        response = _completion_method(self.wrapped)(messages, tools)
        if not isinstance(response, Message):
            raise TypeError(
                f"Provider `{self.provider_name}` returned "
                f"{type(response).__name__} from complete(), not a Message."
            )
        return response

    def complete_with_cancel(
        self,
        messages: list[Message],
        tools: list[dict[str, object]],
        *,
        cancel_requested: Callable[[], bool],
    ) -> Message:
        """Use plugin-native cancellation when the plugin offers it."""
        if isinstance(self.wrapped, CancellableProvider):
            return self.wrapped.complete_with_cancel(
                messages, tools, cancel_requested=cancel_requested
            )
        return self.complete(messages, tools)

    @property
    def supports_image_inputs(self) -> bool | None:
        return _optional_bool(self.wrapped, "supports_image_inputs")

    @property
    def max_images_per_message(self) -> int | None:
        return _optional_int(self.wrapped, "max_images_per_message")

    @property
    def tool_provider_name(self) -> str:
        """Return the provider name exposed to tool registration callbacks."""
        config = _plugin_config(self.wrapped)
        return (
            self.provider_name
            or provider_config_text(config, "provider_name")
            or provider_config_text(config, "name")
            or type(self.wrapped).__name__
        )

    @property
    def image_generation(self) -> ImageGenerator | None:
        wrapped = self.wrapped
        if _optional_bool(wrapped, "supports_image_generation") and isinstance(
            wrapped, ImageGenerator
        ):
            return wrapped
        return None

    def current_model_id(self) -> str | None:
        return _current_model_id(self.wrapped)

    def current_model_info(self) -> ProviderModelInfo | None:
        info = self._model_metadata()
        return info if isinstance(info, ProviderModelInfo) else None

    def image_input_support(self) -> bool | None:
        """Read the selected model's capability even from plugin-defined metadata."""
        support = _optional_bool(self._model_metadata(), "supports_image_inputs")
        if support is not None:
            return support
        return self.supports_image_inputs

    def _model_metadata(self) -> object:
        current_info = _optional_method(self.wrapped, "current_model_info")
        return current_info() if current_info is not None else None

    def current_reasoning_effort(self) -> str | None:
        return provider_config_text(_plugin_config(self.wrapped), "reasoning_effort")

    def fork_for_turn(self) -> Self:
        fork = _optional_method(self.wrapped, "fork_for_turn")
        if fork is None:
            return self
        forked = fork()
        if forked is self.wrapped:
            return self
        return self._wrap_fork(forked)

    def _wrap_fork(self, forked: object) -> Self:
        return type(self)(forked, name=self.registration_name)

    def start_turn(self) -> None:
        start_turn = _optional_method(self.wrapped, "start_turn")
        if start_turn is not None:
            start_turn()

    def set_session_id(self, session_id: str) -> None:
        set_session_id = _optional_method(self.wrapped, "set_session_id")
        if set_session_id is not None:
            set_session_id(session_id)

    def close(self) -> None:
        close = _optional_method(self.wrapped, "close")
        if close is not None:
            close()


class CatalogPluginProvider(PluginProvider):
    """A plugin provider with a selectable model catalog."""

    def __init__(self, wrapped: object, *, name: str, catalog: ModelCatalog) -> None:
        super().__init__(wrapped, name=name)
        self._catalog = catalog

    @property
    @override
    def provider_name(self) -> str:
        if self._catalog is self.wrapped:
            return super().provider_name
        return self.registration_name

    def list_models(self) -> list[ProviderModelInfo]:
        """Return the plugin's selectable models."""
        return self._catalog.list_models()

    @override
    def current_model_id(self) -> str | None:
        return self._catalog.current_model_id()

    @override
    def _model_metadata(self) -> object:
        return self._catalog.current_model_info()

    def set_model(self, model_id: str, *, reasoning_effort: str | None = None) -> None:
        """Select a catalog model and record the resolved reasoning effort."""
        if self._catalog is self.wrapped:
            reasoning_effort = select_catalog_model(
                self.list_models(),
                provider_name=self.provider_name or self.registration_name,
                model_id=model_id,
                reasoning_effort=reasoning_effort,
            ).reasoning_effort
        self._catalog.set_model(model_id, reasoning_effort=reasoning_effort)
        if self._catalog is self.wrapped:
            config = _plugin_config(self.wrapped)
            if hasattr(config, "reasoning_effort"):
                # A plugin's own set_model may ignore effort; keep config in step.
                with suppress(AttributeError, TypeError):
                    setattr(config, "reasoning_effort", reasoning_effort)

    @override
    def _wrap_fork(self, forked: object) -> Self:
        catalog: ModelCatalog = (
            forked
            if self._catalog is self.wrapped
            and isinstance(forked, ModelCatalogProvider)
            else _StaticCatalog(
                forked, name=self.registration_name, models=self.list_models()
            )
        )
        return type(self)(forked, name=self.registration_name, catalog=catalog)


class _StaticCatalog:
    """Select models from a plugin's ``list_provider_models`` result."""

    def __init__(
        self, provider: object, *, name: str, models: list[ProviderModelInfo]
    ) -> None:
        self._provider = provider
        self._name = name
        self._models = cloned_model_catalog(models)

    def list_models(self) -> list[ProviderModelInfo]:
        return cloned_model_catalog(self._models)

    def current_model_id(self) -> str | None:
        return provider_config_text(_plugin_config(self._provider), "model")

    def current_model_info(self) -> ProviderModelInfo | None:
        current_model = self.current_model_id()
        for model in self._models:
            if model.id == current_model:
                return model.model_copy(deep=True)
        return None

    def set_model(self, model_id: str, *, reasoning_effort: str | None = None) -> None:
        config = _plugin_config(self._provider)
        if config is None:
            raise ValueError("Provider does not expose a mutable config.model")
        selection = select_catalog_model(
            self._models,
            provider_name=self._name,
            model_id=model_id,
            reasoning_effort=reasoning_effort,
        )
        apply_provider_config_selection(config, selection)


def apply_provider_config_selection(
    config: object, selection: CatalogSelection
) -> None:
    """Write the selected model and an optional effort to a provider config."""
    if hasattr(config, "reasoning_effort"):
        setattr(config, "reasoning_effort", selection.reasoning_effort)
    if not hasattr(config, "model"):
        raise ValueError("Provider config does not expose a mutable model")
    setattr(config, "model", selection.model)


def normalize_plugin_catalog_config(
    provider: ModelCatalogProvider, *, reasoning_effort: str | None
) -> None:
    """Normalize the selected config without invoking a plugin's model switch."""
    wrapped = (
        provider.wrapped if isinstance(provider, CatalogPluginProvider) else provider
    )
    config = _plugin_config(wrapped)
    model_id = provider_config_text(config, "model")
    if model_id is not None:
        selection = select_catalog_model(
            provider.list_models(),
            provider_name=provider.provider_name or "unknown",
            model_id=model_id,
            reasoning_effort=reasoning_effort,
        )
        apply_provider_config_selection(config, selection)


def _plugin_config(provider: object) -> object:
    return getattr(provider, "config", None)


def read_provider_identity(provider: object) -> ProviderIdentity:
    """Read optional identity fields on an object outside the Provider protocol."""
    model = _current_model_id(provider)
    return ProviderIdentity(
        name=provider_config_text(provider, "provider_name") or "unknown",
        model=model.strip() or None if model is not None else None,
        reasoning_effort=provider_config_text(
            _plugin_config(provider), "reasoning_effort"
        ),
    )


def _current_model_id(provider: object) -> str | None:
    current_model = _optional_method(provider, "current_model_id")
    if current_model is None:
        return provider_config_text(_plugin_config(provider), "model")
    model_id = current_model()
    return model_id if isinstance(model_id, str) else None


def _optional_method(target: object, name: str) -> Callable[..., object] | None:
    method = getattr(target, name, None)
    return method if callable(method) else None


def _completion_method(
    provider: object,
) -> Callable[[list[Message], list[dict[str, object]]], object]:
    complete = _optional_method(provider, "complete")
    if complete is None:
        raise InvalidPluginProviderError(
            "A provider must implement `complete(messages, tools)`."
        )
    return complete


def provider_config_text(config: object, name: str) -> str | None:
    """Normalize an optional text attribute on a provider or config object."""
    value = getattr(config, name, None)
    return value.strip() or None if isinstance(value, str) else None


def _optional_bool(target: object, name: str) -> bool | None:
    value = getattr(target, name, None)
    return value if isinstance(value, bool) else None


def _optional_int(target: object, name: str) -> int | None:
    value = getattr(target, name, None)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


__all__ = [
    "CatalogPluginProvider",
    "InvalidPluginProviderError",
    "ModelCatalog",
    "PluginProvider",
    "adapt_plugin_provider",
]
