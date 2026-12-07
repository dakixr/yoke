"""Custom provider plugin discovery and construction."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from types import ModuleType

from yoke.ai.providers.base import (
    ModelCatalogProvider,
    Provider,
    ProviderModelInfo,
)
from yoke.ai.providers.model_selection import UnknownModelError
from yoke.ai.providers.plugin_adapter import (
    InvalidPluginProviderError,
    adapt_plugin_provider,
    normalize_plugin_catalog_config,
)


@dataclass(slots=True, frozen=True)
class ProviderPluginContext:
    """ProviderPluginContext."""

    name: str
    home: Path
    env: Mapping[str, str]
    model: str | None = None
    reasoning_effort: str | None = None
    session_id: str | None = None


@dataclass(slots=True, frozen=True)
class LoadedProviderPlugin:
    """LoadedProviderPlugin."""

    name: str
    source_path: Path
    factory: Callable[[ProviderPluginContext], object]
    list_models: Callable[[ProviderPluginContext], list[ProviderModelInfo]] | None = (
        None
    )


@dataclass(slots=True, frozen=True)
class ProviderPluginLoadFailure:
    """A provider plugin that could not be imported or registered."""

    source_path: Path
    error: str


@dataclass(slots=True, frozen=True)
class ProviderPluginDiscovery:
    """Valid provider plugins and failures found during one discovery pass."""

    plugins: tuple[LoadedProviderPlugin, ...]
    failures: tuple[ProviderPluginLoadFailure, ...]


RegisterProviderFunc = Callable[[ProviderPluginContext], object]
ListProviderModelsFunc = Callable[[ProviderPluginContext], list[ProviderModelInfo]]


def load_global_provider_plugins(*, home: Path) -> list[LoadedProviderPlugin]:
    """Load valid global provider plugins, omitting invalid plugins."""
    return list(discover_global_provider_plugins(home=home).plugins)


def discover_global_provider_plugins(*, home: Path) -> ProviderPluginDiscovery:
    """Discover global provider plugins without discarding load failures."""
    resolved_home = home.resolve()
    provider_dir = resolved_home / ".yoke" / "providers"
    if not provider_dir.is_dir():
        return ProviderPluginDiscovery(plugins=(), failures=())
    plugins: list[LoadedProviderPlugin] = []
    failures: list[ProviderPluginLoadFailure] = []
    seen: dict[str, LoadedProviderPlugin] = {}
    for path in _iter_provider_module_paths(provider_dir):
        try:
            module = _load_provider_module(path)
            register_provider = getattr(module, "register_provider", None)
            list_provider_models = getattr(module, "list_provider_models", None)
            if not callable(register_provider):
                raise ValueError(
                    f"Provider plugin `{path}` is invalid. Define "
                    "`register_provider(context)` to return a "
                    "provider instance."
                )
            if list_provider_models is not None and not callable(list_provider_models):
                raise ValueError(
                    f"Provider plugin `{path}` is invalid. "
                    "`list_provider_models(context)` must be callable "
                    "when defined."
                )
            provider_name = getattr(module, "PROVIDER_NAME", path.stem)
            if not isinstance(provider_name, str) or not provider_name.strip():
                raise ValueError(
                    f"Provider plugin `{path}` is invalid. "
                    "`PROVIDER_NAME` must be a non-empty string."
                )
            normalized_name = provider_name.strip().lower()
            existing = seen.get(normalized_name)
            if existing is not None:
                raise ValueError(
                    f"Conflicting provider name `{normalized_name}` from "
                    f"`{path}`. It is already registered by "
                    f"`{existing.source_path}`."
                )
        except Exception as exc:  # noqa: BLE001 - a broken plugin becomes a load failure; other plugins still load
            sys.modules.pop(_provider_module_name(path), None)
            failures.append(ProviderPluginLoadFailure(source_path=path, error=str(exc)))
            continue
        plugin = LoadedProviderPlugin(
            name=normalized_name,
            source_path=path,
            factory=register_provider,
            list_models=(
                _validated_model_lister(list_provider_models)
                if callable(list_provider_models)
                else None
            ),
        )
        plugins.append(plugin)
        seen[plugin.name] = plugin
    return ProviderPluginDiscovery(
        plugins=tuple(plugins),
        failures=tuple(failures),
    )


def create_custom_provider(
    name: str,
    *,
    model: str | None = None,
    reasoning_effort: str | None = None,
    session_id: str | None = None,
    home: Path,
    env: Mapping[str, str] | None = None,
) -> Provider | None:
    """create_custom_provider."""
    normalized = name.strip().lower()
    resolved_env = os.environ if env is None else env
    for plugin in load_global_provider_plugins(home=home):
        if plugin.name != normalized:
            continue
        context = ProviderPluginContext(
            name=plugin.name,
            home=home.resolve(),
            model=model,
            reasoning_effort=reasoning_effort if model is not None else None,
            session_id=session_id,
            env=resolved_env,
        )
        try:
            provider = plugin.factory(context)
        except UnknownModelError:
            raise
        except Exception as exc:
            raise ValueError(
                f"Could not initialize provider `{plugin.name}` "
                f"from `{plugin.source_path}`: {exc}"
            ) from exc
        try:
            adapted = adapt_plugin_provider(
                provider,
                name=plugin.name,
                load_catalog=_catalog_loader(plugin, context),
            )
        except InvalidPluginProviderError as exc:
            _close_plugin_object(provider)
            raise ValueError(
                f"Provider `{plugin.name}` from `{plugin.source_path}` "
                "is invalid. It must return an object with "
                "`complete(messages, tools)`."
            ) from exc
        except Exception:
            _close_plugin_object(provider)
            raise
        try:
            if isinstance(adapted, ModelCatalogProvider):
                normalize_plugin_catalog_config(
                    adapted, reasoning_effort=context.reasoning_effort
                )
        except Exception:
            with suppress(Exception):
                adapted.close()
            raise
        return adapted
    return None


def available_custom_provider_names(*, home: Path) -> list[str]:
    """available_custom_provider_names."""
    return [plugin.name for plugin in load_global_provider_plugins(home=home)]


def list_custom_provider_models(
    name: str,
    *,
    model: str | None = None,
    reasoning_effort: str | None = None,
    home: Path,
    env: Mapping[str, str] | None = None,
) -> list[ProviderModelInfo] | None:
    """Return a custom provider plugin model catalog when available."""
    normalized = name.strip().lower()
    resolved_env = os.environ if env is None else env
    for plugin in load_global_provider_plugins(home=home):
        if plugin.name != normalized:
            continue
        context = ProviderPluginContext(
            name=plugin.name,
            home=home.resolve(),
            model=model,
            reasoning_effort=reasoning_effort,
            env=resolved_env,
        )
        if plugin.list_models is not None:
            try:
                return [
                    model_info.model_copy(deep=True)
                    for model_info in plugin.list_models(context)
                ]
            except Exception as exc:
                raise ValueError(
                    "Could not load model catalog for provider "
                    f"`{plugin.name}` "
                    f"from `{plugin.source_path}`: {exc}"
                ) from exc
        provider = adapt_plugin_provider(plugin.factory(context), name=plugin.name)
        try:
            if isinstance(provider, ModelCatalogProvider):
                return provider.list_models()
            return None
        finally:
            provider.close()
    return None


def _iter_provider_module_paths(directory: Path) -> list[Path]:
    return [
        path
        for path in sorted(directory.glob("*.py"))
        if path.name != "__init__.py" and not path.name.startswith("_")
    ]


def _load_provider_module(path: Path) -> ModuleType:
    module_name = _provider_module_name(path)
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ValueError(f"Unable to load provider module: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop(module_name, None)
        raise ValueError(
            f"Could not load provider plugin `{path}`. "
            f"The Python module failed to import: {exc}"
        ) from exc
    return module


def _provider_module_name(path: Path) -> str:
    return (
        "yoke_external_providers_"
        + hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16]
    )


def _validated_model_lister(
    list_models: Callable[[ProviderPluginContext], object],
) -> ListProviderModelsFunc:
    """Check a plugin catalog's item types each time it is listed."""

    def validated(context: ProviderPluginContext) -> list[ProviderModelInfo]:
        models = list_models(context)
        if not isinstance(models, Iterable):
            raise TypeError("list_provider_models(context) must return a list")
        catalog: list[ProviderModelInfo] = []
        for model in models:
            if not isinstance(model, ProviderModelInfo):
                raise TypeError(
                    "list_provider_models(context) must return ProviderModelInfo items"
                )
            catalog.append(model)
        return catalog

    return validated


def _catalog_loader(
    plugin: LoadedProviderPlugin, context: ProviderPluginContext
) -> Callable[[], list[ProviderModelInfo]] | None:
    list_models = plugin.list_models
    if list_models is None:
        return None
    # Catalog discovery must not inherit the requested thinking effort.
    return lambda: list_models(replace(context, reasoning_effort=None))


def _close_plugin_object(provider: object) -> None:
    """Close a plugin object that failed validation, keeping the original error."""
    with suppress(Exception):
        close = getattr(provider, "close", None)
        if callable(close):
            close()
