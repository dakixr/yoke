"""Translate the native Yoke provider catalog into ACP model metadata."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping

from yoke._json import is_mapping
from yoke.acp.native import NativeClient, fail
from yoke.acp.state import ModelCatalog, ModelEntry


def _resolve_effort(
    model: Mapping[str, object],
    provider: Mapping[str, object],
    efforts: list[str],
) -> str | None:
    raw = (
        model.get("defaultReasoningEffort")
        if "defaultReasoningEffort" in model
        else provider.get("currentReasoningEffort")
    )
    effort = raw if isinstance(raw, str) else None
    if effort not in efforts:
        return efforts[0] if efforts else None
    return effort


def _build_entry(
    model: Mapping[str, object],
    provider: Mapping[str, object],
    names: Counter[str],
) -> tuple[str, ModelEntry]:
    provider_id = str(model["provider"])
    raw_id = str(model["id"])
    name = str(model["name"])
    raw_efforts = model["reasoningEfforts"]
    efforts = (
        [item for item in raw_efforts if isinstance(item, str)]
        if isinstance(raw_efforts, list)
        else []
    )
    caps = model["capabilities"]
    images = bool(caps.get("images")) if isinstance(caps, Mapping) else False
    raw_ctx = model.get("contextWindowTokens")
    ctx = raw_ctx if type(raw_ctx) is int else None
    model_id = f"{provider_id}:{raw_id}"
    entry: ModelEntry = {
        "id": model_id,
        "name": f"{name} ({provider_id})" if names[name] > 1 else name,
        "provider": provider_id,
        "reasoningEfforts": efforts,
        "defaultReasoningEffort": _resolve_effort(model, provider, efforts),
        "images": images,
        "contextWindowTokens": ctx,
    }
    return model_id, entry


def _apply_default_selection(
    response: Mapping[str, object], result: ModelCatalog, default: str | None
) -> str:
    selection = response.get("defaultSelection")
    if isinstance(selection, Mapping):
        configured = f"{selection.get('provider')}:{selection.get('model')}"
        if configured in result:
            default = configured
            effort = selection.get("reasoningEffort")
            if (
                isinstance(effort, str)
                and effort in result[configured]["reasoningEfforts"]
            ):
                result[configured]["defaultReasoningEffort"] = effort
    return default or next(iter(result))


async def discover(
    native: NativeClient,
    directory: str | None = None,
) -> tuple[ModelCatalog, str]:
    """Return ready provider models and the native default selection."""
    params: dict[str, str] = {"directory": directory} if directory else {}
    response = await native.request("GET", "provider", params=params)
    providers = response["data"]
    models = await native.data("GET", "model", params=params)
    if not isinstance(providers, list) or not isinstance(models, list):
        raise fail("Native catalog response is invalid")
    ready: dict[str, Mapping[str, object]] = {
        str(provider["id"]): provider
        for provider in providers
        if is_mapping(provider) and provider.get("ready") is True
    }
    names = Counter(
        str(model["name"])
        for model in models
        if is_mapping(model) and model.get("provider") in ready
    )
    result: ModelCatalog = {}
    default: str | None = None
    for model in models:
        if not is_mapping(model):
            continue
        provider = ready.get(str(model.get("provider")))
        if provider is None:
            continue
        model_id, entry = _build_entry(model, provider, names)
        result[model_id] = entry
        if default is None and provider.get("currentModel") == model.get("id"):
            default = model_id
    if not result:
        raise fail("Native catalog has no models with a ready provider")
    return result, _apply_default_selection(response, result, default)
