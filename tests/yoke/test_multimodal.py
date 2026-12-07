from __future__ import annotations

from types import SimpleNamespace

import pytest

from yoke.agent.models import (
    Message,
    MessageImageURL,
    MessageImageURLContentPart,
    MessageTextContentPart,
)
from yoke.agent.multimodal import messages_for_provider_capabilities
from yoke.ai.providers.base import (
    ModelCatalogProvider,
    ProviderDefaults,
    ProviderModelInfo,
    provider_identity,
)
from yoke.ai.providers.plugin_adapter import adapt_plugin_provider


class _TwoImageProvider(ProviderDefaults):
    supports_image_inputs = True
    max_images_per_request = 2

    def complete(
        self, messages: list[Message], tools: list[dict[str, object]]
    ) -> Message:
        del messages, tools
        return Message.assistant("done")


def _image_message(index: int) -> Message:
    return Message.user(
        [
            MessageTextContentPart(text=f"image {index}"),
            MessageImageURLContentPart(
                image_url=MessageImageURL(url=f"data:image/png;base64,{index}"),
                label=f"[Image #{index}]",
            ),
        ]
    )


@pytest.mark.parametrize(
    "model_info",
    [
        ProviderModelInfo(
            id="text",
            display_name="Text",
            context_window_tokens=1000,
            supports_image_inputs=False,
        ),
        SimpleNamespace(supports_image_inputs=False),
    ],
)
def test_wrapped_plugin_with_only_current_model_info_omits_images(
    model_info: ProviderModelInfo | SimpleNamespace,
) -> None:
    class TextPlugin:
        supports_image_inputs = True

        def complete(
            self, messages: list[Message], tools: list[dict[str, object]]
        ) -> Message:
            return Message.assistant("done")

        def current_model_info(self) -> ProviderModelInfo | SimpleNamespace:
            return model_info

    provider = adapt_plugin_provider(TextPlugin(), name="text")
    original = _image_message(1)
    projected = messages_for_provider_capabilities([original], provider)[0]
    assert isinstance(projected.content, list)
    assert isinstance(projected.content[1], MessageTextContentPart)
    assert projected.content[1].text.startswith("[Image omitted:")
    assert isinstance(original.content, list)
    assert isinstance(original.content[1], MessageImageURLContentPart)


def test_wrapped_plugin_forwards_standalone_current_model_id() -> None:
    class ModelIdPlugin:
        def complete(
            self, messages: list[Message], tools: list[dict[str, object]]
        ) -> Message:
            return Message.assistant("done")

        def current_model_id(self) -> str:
            return "model-id"

    provider = adapt_plugin_provider(ModelIdPlugin(), name="plugin")
    assert provider.current_model_id() == "model-id"
    assert provider_identity(provider).name == "unknown"


def test_wrapped_plugin_reads_live_image_support_after_model_switch() -> None:
    class Plugin:
        config = SimpleNamespace(model="vision")

        @property
        def supports_image_inputs(self) -> bool:
            return self.config.model == "vision"

        def complete(
            self, messages: list[Message], tools: list[dict[str, object]]
        ) -> Message:
            return Message.assistant("done")

    provider = adapt_plugin_provider(
        Plugin(),
        name="plugin",
        load_catalog=lambda: [
            ProviderModelInfo(id=model, display_name=model, context_window_tokens=1000)
            for model in ("vision", "text")
        ],
    )
    assert isinstance(provider, ModelCatalogProvider)
    original = _image_message(1)
    assert messages_for_provider_capabilities([original], provider) == [original]

    provider.set_model("text")
    projected = messages_for_provider_capabilities([original], provider)[0]
    assert isinstance(projected.content, list)
    assert isinstance(projected.content[1], MessageTextContentPart)
    assert projected.content[1].text.startswith("[Image omitted:")


def test_provider_projection_preserves_images_without_a_request_wide_limit() -> None:
    original = [_image_message(1), _image_message(2), _image_message(3)]

    projected = messages_for_provider_capabilities(original, _TwoImageProvider())

    assert isinstance(projected[0].content, list)
    assert isinstance(projected[0].content[1], MessageImageURLContentPart)
    assert projected == original
    assert projected[0] is not original[0]
    assert isinstance(projected[1].content, list)
    assert isinstance(projected[1].content[1], MessageImageURLContentPart)
    assert isinstance(projected[2].content, list)
    assert isinstance(projected[2].content[1], MessageImageURLContentPart)

    assert isinstance(original[0].content, list)
    assert isinstance(original[0].content[1], MessageImageURLContentPart)


def test_wrapped_codex_plugin_keeps_hosted_image_generation() -> None:
    from yoke.agent.tools.image_generation import provider_supports_image_generation

    class CodexPlugin:
        provider_name = "codex"
        supports_image_generation = True

        def complete(
            self, messages: list[Message], tools: list[dict[str, object]]
        ) -> Message:
            return Message.assistant("done")

        def generate_image(self, *, prompt: str) -> str:
            return prompt

    plugin = CodexPlugin()
    provider = adapt_plugin_provider(plugin, name="codex")
    assert provider.image_generation is plugin
    assert provider_supports_image_generation(provider)
