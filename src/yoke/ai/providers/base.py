"""Base provider protocol and error types for AI providers."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, Self, cast, override, runtime_checkable

from pydantic import BaseModel, Field, field_validator, model_validator

if TYPE_CHECKING:
    import httpx

    from yoke.agent.models import ConversationEntry

from yoke.agent.models import Message

ProviderEventHandler = Callable[[str, dict[str, object]], None]
_PROVIDER_EVENT_HANDLER: ContextVar[ProviderEventHandler | None] = ContextVar(
    "yoke_provider_event_handler",
    default=None,
)


@contextmanager
def provider_event_handler(
    handler: ProviderEventHandler | None,
) -> Generator[None]:
    """Route provider telemetry from the current request to a handler."""
    token = _PROVIDER_EVENT_HANDLER.set(handler)
    try:
        yield
    finally:
        _PROVIDER_EVENT_HANDLER.reset(token)


def emit_provider_event(event: str, payload: dict[str, object]) -> None:
    """Emit provider telemetry when the caller installed a handler."""
    handler = _PROVIDER_EVENT_HANDLER.get()
    if handler is not None:
        handler(event, payload)


class ProviderError(RuntimeError):
    """Base error raised by AI provider implementations."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        partial_messages: list[Message] | None = None,
        partial_conversation_entries: list[ConversationEntry] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.partial_messages = partial_messages
        self.partial_conversation_entries = partial_conversation_entries


class ProviderRateLimitError(ProviderError):
    """Error raised when the provider returns a rate limit response."""

    def __init__(
        self, message: str, *, retry_after_seconds: float | None = None
    ) -> None:
        super().__init__(message, status_code=429)
        self.retry_after_seconds = retry_after_seconds


class ProviderServerError(ProviderError):
    """Error raised for 5xx server errors from the provider."""


class ProviderCancelledError(ProviderError):
    """Error raised when a provider request is cancelled by the caller."""

    def __init__(self, message: str = "Provider request cancelled.") -> None:
        super().__init__(message)


class ProviderModelInfo(BaseModel):
    """Provider-advertised metadata for one selectable model."""

    id: str
    display_name: str
    context_window_tokens: int
    thinking_levels: tuple[str, ...] = Field(default_factory=tuple)
    default_thinking_level: str | None = None
    supports_image_inputs: bool | None = None
    system_messages: tuple[Message, ...] = Field(default_factory=tuple)

    @field_validator("id", "display_name")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        """Ensure provider model metadata uses non-empty identifiers."""
        normalized = value.strip()
        if not normalized:
            raise ValueError("Provider model metadata must not be empty.")
        return normalized

    @field_validator("context_window_tokens")
    @classmethod
    def validate_context_window_tokens(cls, value: int) -> int:
        """Ensure context window metadata is a positive token count."""
        if value <= 0:
            raise ValueError("context_window_tokens must be positive")
        return value

    @field_validator("thinking_levels")
    @classmethod
    def validate_thinking_levels(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Normalize and validate thinking levels for a provider model."""
        return tuple(level.strip().lower() for level in value if level.strip())

    @field_validator("default_thinking_level")
    @classmethod
    def validate_default_thinking_level(cls, value: str | None) -> str | None:
        """Normalize the optional default thinking level."""
        if value is None:
            return None
        normalized = value.strip().lower()
        if not normalized:
            raise ValueError("default_thinking_level must not be empty")
        return normalized

    @model_validator(mode="after")
    def validate_default_is_supported(self) -> ProviderModelInfo:
        """Require a declared default to be one of the supported levels."""
        if (
            self.default_thinking_level is not None
            and self.default_thinking_level not in self.thinking_levels
        ):
            raise ValueError("default_thinking_level must appear in thinking_levels")
        return self

    @field_validator("system_messages")
    @classmethod
    def validate_system_messages(
        cls, value: tuple[Message, ...]
    ) -> tuple[Message, ...]:
        """Require provider/model prompt contributions to be system messages."""
        messages: list[Message] = []
        for message in value:
            if message.role != "system":
                raise ValueError("system_messages must have role='system'")
            messages.append(message.model_copy(deep=True))
        return tuple(messages)


@runtime_checkable
class ModelCatalogProvider(Protocol):
    """Protocol for providers that expose selectable model metadata."""

    @property
    def provider_name(self) -> str:
        """Return the provider's current name."""
        ...

    def list_models(self) -> list[ProviderModelInfo]:
        """Return all selectable models for this provider."""
        ...

    def current_model_id(self) -> str | None:
        """Return the currently selected model identifier."""
        ...

    def current_model_info(self) -> ProviderModelInfo | None:
        """Return metadata for the currently selected model."""
        ...

    def set_model(self, model_id: str, *, reasoning_effort: str | None = None) -> None:
        """Switch the active model, optionally updating thinking level."""
        ...


@runtime_checkable
class ImageGenerator(Protocol):
    """Image generation surface offered by providers with hosted image tools."""

    def generate_image(self, *, prompt: str) -> str:
        """Return a base64-encoded image generated from the prompt."""
        ...


@runtime_checkable
class ImageEditor(Protocol):
    """Optional reference image support for a hosted image generator."""

    def edit_image(self, *, prompt: str, image_urls: list[str]) -> str:
        """Return a base64-encoded image generated from references and the prompt."""
        ...


class CompletionProvider(Protocol):
    """The provider method needed for a direct, stateless completion."""

    def complete(
        self, messages: list[Message], tools: list[dict[str, object]]
    ) -> Message:
        """Send messages to the provider and return the assistant response."""
        ...


@runtime_checkable
class Provider(CompletionProvider, Protocol):
    """Protocol for AI provider implementations.

    Built-ins get every member from ``BaseProvider``. Other providers can
    subclass ``ProviderDefaults`` and implement only ``complete()``. Provider
    plugins are adapted at load time, so a plugin may return any object with
    ``complete(messages, tools)``.
    """

    @property
    def provider_name(self) -> str:
        """Provider name used for attribution and model selection, or empty."""
        ...

    @property
    def supports_image_inputs(self) -> bool | None:
        """Whether the provider accepts image inputs, or None when unknown."""
        ...

    @property
    def max_images_per_message(self) -> int | None:
        """Maximum images in one provider message, or None for no limit."""
        ...

    @property
    def image_generation(self) -> ImageGenerator | None:
        """Hosted image generation, when the provider offers it."""
        ...

    def current_model_id(self) -> str | None:
        """Return the selected model identifier, when known."""
        ...

    def current_model_info(self) -> ProviderModelInfo | None:
        """Return catalog metadata for the selected model, when known."""
        ...

    def current_reasoning_effort(self) -> str | None:
        """Return the selected reasoning effort, when known."""
        ...

    def fork_for_turn(self) -> Provider:
        """Return a provider with independent request state."""
        ...

    def start_turn(self) -> None:
        """Note that a new logical user turn is starting."""
        ...

    def set_session_id(self, session_id: str) -> None:
        """Bind provider-side session state to a new identifier."""
        ...

    def close(self) -> None:
        """Release provider resources."""
        ...


class ProviderDefaults:
    """Defaults for every ``Provider`` member except ``complete()``.

    The defaults describe a provider with no name, no model metadata, no
    image generation, and no per-turn or session state. ``fork_for_turn``
    returns the same instance, which makes ``fork_provider`` warn that request
    state is shared.
    """

    provider_name: str = ""
    supports_image_inputs: bool | None = None
    max_images_per_message: int | None = None

    @property
    def image_generation(self) -> ImageGenerator | None:
        """Return no image generator."""
        return None

    def current_model_id(self) -> str | None:
        """Return no model identifier."""
        return None

    def current_model_info(self) -> ProviderModelInfo | None:
        """Return no model metadata."""
        return None

    def current_reasoning_effort(self) -> str | None:
        """Return no reasoning effort."""
        return None

    def fork_for_turn(self) -> Self:
        """Share this instance; override to isolate request state."""
        return self

    def start_turn(self) -> None:
        """Ignore turn boundaries."""

    def set_session_id(self, session_id: str) -> None:
        """Ignore session identifiers."""
        del session_id

    def close(self) -> None:
        """Release nothing."""


class ProviderModelConfig(Protocol):
    """Mutable model fields on every built-in provider configuration."""

    model: str
    reasoning_effort: str | None


class ProviderConfig(Protocol):
    """The configuration copy operation used when a provider forks."""

    def model_copy(self, *, deep: bool = False) -> Self: ...


class Closeable(Protocol):
    """The public client lifecycle needed by the built-in provider defaults."""

    def close(self) -> None: ...


class BaseProvider[ConfigT: ProviderConfig, ClientT: Closeable](ProviderDefaults):
    """Defaults for built-in providers; other providers can use ProviderDefaults.

    Each subclass owns its config and transport. The two transport hooks cover
    construction and borrowing without introspecting private client state.
    """

    config: ConfigT
    _client: ClientT
    _owns_client: bool
    _sleep: Callable[[float], None]
    supports_image_generation: bool = False

    @property
    @override
    def image_generation(self) -> ImageGenerator | None:
        """Return this provider when it declares hosted image generation."""
        if self.supports_image_generation and isinstance(self, ImageGenerator):
            return self
        return None

    @override
    def current_model_id(self) -> str | None:
        from yoke.ai.providers.plugin_adapter import provider_config_text

        return provider_config_text(self.config, "model")

    @override
    def current_reasoning_effort(self) -> str | None:
        from yoke.ai.providers.plugin_adapter import provider_config_text

        return provider_config_text(self.config, "reasoning_effort")

    def _new_client(self) -> ClientT:
        raise NotImplementedError

    def _fork_client(self) -> httpx.Client | None:
        raise NotImplementedError

    @override
    def fork_for_turn(self) -> Self:
        """Copy request state and preserve borrowed transport ownership."""
        factory = cast(Callable[..., Self], type(self))
        return factory(
            self.config.model_copy(deep=True),
            http_client=self._fork_client(),
            sleep=self._sleep,
        )

    def set_model(self, model_id: str, *, reasoning_effort: str | None = None) -> None:
        from yoke.ai.providers.model_selection import select_catalog_model
        from yoke.ai.providers.plugin_adapter import apply_provider_config_selection

        if not isinstance(self, ModelCatalogProvider):
            raise ValueError("The current provider does not support model switching.")
        selection = select_catalog_model(
            self.list_models(),
            provider_name=self.provider_name,
            model_id=model_id,
            reasoning_effort=reasoning_effort,
        )
        apply_provider_config_selection(self.config, selection)

    def complete(
        self, messages: list[Message], tools: list[dict[str, object]]
    ) -> Message:
        return self.complete_with_cancel(messages, tools, cancel_requested=never_cancel)

    def complete_with_cancel(
        self,
        messages: list[Message],
        tools: list[dict[str, object]],
        *,
        cancel_requested: Callable[[], bool],
    ) -> Message:
        return self._with_request_cancellation(
            lambda: self._complete_impl(
                messages, tools, cancel_requested=cancel_requested
            ),
            cancel_requested=cancel_requested,
        )

    def _complete_impl(
        self,
        messages: list[Message],
        tools: list[dict[str, object]],
        *,
        cancel_requested: Callable[[], bool],
    ) -> Message:
        raise NotImplementedError

    def _with_request_cancellation(
        self, action: Callable[[], Message], *, cancel_requested: Callable[[], bool]
    ) -> Message:
        from yoke.ai.providers.cancellation import cancellation_watcher

        if not self._owns_client:
            return action()

        def rebuild() -> None:
            self._client = self._new_client()

        with cancellation_watcher(
            cancel_requested, lambda: self._client.close(), rebuild=rebuild
        ):
            return action()

    @override
    def close(self) -> None:
        if self._owns_client:
            self._client.close()


@dataclass(frozen=True, slots=True)
class ProviderIdentity:
    """Normalized provider metadata for attribution and model selection."""

    name: str
    model: str | None
    reasoning_effort: str | None


def provider_identity(provider: object) -> ProviderIdentity:
    """Return provider metadata, with ``unknown`` for an unnamed provider."""

    if not isinstance(provider, Provider):
        from yoke.ai.providers.plugin_adapter import read_provider_identity

        return read_provider_identity(provider)

    def text(value: str | None) -> str | None:
        return value.strip() or None if value is not None else None

    return ProviderIdentity(
        name=text(provider.provider_name) or "unknown",
        model=text(provider.current_model_id()),
        reasoning_effort=text(provider.current_reasoning_effort()),
    )


def fork_provider(provider: Provider) -> Provider:
    """Fork explicitly, warning when a provider offers no isolation.

    Built-ins preserve injected transports without taking ownership of them.
    Other providers must override fork_for_turn for independent request state.
    For compatibility, a fork that returns the same instance shares it with a
    warning rather than guessing a constructor and dropping injected
    dependencies.
    """
    forked = provider.fork_for_turn()
    if forked is not provider:
        return forked
    logging.getLogger(__name__).warning(
        "Provider %s fork_for_turn() returned the original instance; "
        "request state is shared. "
        "Implement fork_for_turn() to return an independent provider.",
        type(provider).__name__,
    )
    return provider


@runtime_checkable
class CancellableProvider(Protocol):
    """Optional protocol for providers that support cooperative cancellation."""

    def complete_with_cancel(
        self,
        messages: list[Message],
        tools: list[dict[str, object]],
        *,
        cancel_requested: Callable[[], bool],
    ) -> Message:
        """Complete while observing the supplied cancellation callback."""
        ...


def complete_with_cancel(
    provider: CompletionProvider,
    messages: list[Message],
    tools: list[dict[str, object]],
    *,
    cancel_requested: Callable[[], bool] | None = None,
) -> Message:
    """Use provider-native cancellation when available."""
    if cancel_requested is not None and cancel_requested():
        raise ProviderCancelledError()
    if isinstance(provider, CancellableProvider):
        try:
            response = provider.complete_with_cancel(
                messages,
                tools,
                cancel_requested=cancel_requested or never_cancel,
            )
        except ProviderError as exc:
            if cancel_requested is not None and cancel_requested():
                raise ProviderCancelledError() from exc
            raise
    else:
        response = provider.complete(messages, tools)
    # usage imports provider_identity; importing here avoids a module cycle.
    from yoke.ai.providers.usage import record_provider_usage

    record_provider_usage(provider, response)
    if cancel_requested is not None and cancel_requested():
        raise ProviderCancelledError()
    return response


def never_cancel() -> bool:
    """Return false for APIs that require a cancellation callback."""
    return False


def sleep_with_cancel(
    seconds: float,
    *,
    cancel_requested: Callable[[], bool],
    sleep: Callable[[float], None] = time.sleep,
    interval_seconds: float = 0.1,
) -> None:
    """Sleep in small increments so provider retry backoff can be cancelled."""
    if sleep is not time.sleep:
        if cancel_requested():
            raise ProviderCancelledError()
        sleep(max(0.0, seconds))
        if cancel_requested():
            raise ProviderCancelledError()
        return
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if cancel_requested():
            raise ProviderCancelledError()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(interval_seconds, remaining))
