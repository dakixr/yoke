"""OpenCode Go multi-protocol provider."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import override

import httpx

from yoke._tls import tls_verification_enabled
from yoke.agent.models import Message
from yoke.ai.providers.base import BaseProvider, ProviderModelInfo
from yoke.ai.providers.model_selection import (
    ModelCatalogMixin,
    cloned_model_catalog,
    set_config_model_from_catalog,
)
from yoke.ai.providers.openai_compat import (
    OpenAICompatibleConfig,
    OpenAICompatibleProvider,
)
from yoke.ai.providers.opencode_go.catalog import (
    MODEL_PROTOCOLS,
    PROVIDER_NAME,
    OpenCodeGoConfig,
    _max_output_tokens,
    _normalize_model_id,
)
from yoke.ai.providers.opencode_go.chat import GoChatProvider
from yoke.ai.providers.responses import ResponsesRequestConfig, complete_response


class OpenCodeGoProvider(
    ModelCatalogMixin[OpenCodeGoConfig], BaseProvider[OpenCodeGoConfig, httpx.Client]
):
    provider_name = PROVIDER_NAME
    supports_image_inputs = True
    max_images_per_message = 50

    def __init__(
        self,
        config: OpenCodeGoConfig,
        *,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.config = config
        set_config_model_from_catalog(
            self.config,
            self.config.model_catalog,
            provider_name=PROVIDER_NAME,
            model_id=self.config.model,
            reasoning_effort=self.config.reasoning_effort,
        )
        self._sleep = sleep or time.sleep
        self._owns_client = http_client is None
        self._client = http_client or self._new_client()
        self._openai_provider = self._build_openai_provider(config, http_client)

    @override
    def _new_client(self) -> httpx.Client:
        return httpx.Client(
            timeout=self.config.timeout_seconds,
            headers={
                "Content-Type": "application/json",
                "x-opencode-session": self.config.session_id,
            },
            verify=tls_verification_enabled(),
        )

    def _build_openai_provider(
        self,
        config: OpenCodeGoConfig,
        http_client: httpx.Client | None,
    ) -> OpenAICompatibleProvider:
        return GoChatProvider(
            OpenAICompatibleConfig(
                api_key=config.api_key,
                model=config.model,
                base_url=config.base_url,
                timeout_seconds=config.timeout_seconds,
                max_retries=config.max_retries,
                retry_backoff_seconds=config.retry_backoff_seconds,
                max_retry_backoff_seconds=config.max_retry_backoff_seconds,
                max_tokens=_max_output_tokens(config.model),
                reasoning_effort=self._chat_reasoning_effort(),
                provider_name=PROVIDER_NAME,
                model_catalog=config.model_catalog,
                headers={"x-opencode-session": config.session_id},
            ),
            http_client=http_client,
            sleep=self._sleep,
            upstream_model=config.upstream_model,
        )

    @override
    def _fork_client(self) -> httpx.Client | None:
        return None if self._owns_client else self._client

    @override
    def list_models(self) -> list[ProviderModelInfo]:
        return cloned_model_catalog(self.config.model_catalog)

    @override
    def set_model(self, model_id: str, *, reasoning_effort: str | None = None) -> None:
        set_config_model_from_catalog(
            self.config,
            self.list_models(),
            provider_name=PROVIDER_NAME,
            model_id=_normalize_model_id(model_id),
            reasoning_effort=reasoning_effort,
        )
        self._sync_openai_config()

    @override
    def set_session_id(self, session_id: str) -> None:
        """Bind subsequent requests to one stable OpenCode Go session."""
        normalized = session_id.strip()
        if not normalized:
            raise ValueError("session_id must not be empty")
        self.config.session_id = normalized
        self._openai_provider.set_request_header("x-opencode-session", normalized)

    @override
    def complete(
        self, messages: list[Message], tools: list[dict[str, object]]
    ) -> Message:
        self._sync_openai_config()
        if MODEL_PROTOCOLS.get(self.config.model) == "responses":
            return self._complete_responses(
                messages,
                tools,
                cancel_requested=lambda: False,
            )
        return self._openai_provider.complete(messages, tools)

    @override
    def complete_with_cancel(
        self,
        messages: list[Message],
        tools: list[dict[str, object]],
        *,
        cancel_requested: Callable[[], bool],
    ) -> Message:
        self._sync_openai_config()
        if MODEL_PROTOCOLS.get(self.config.model) == "responses":
            return self._with_request_cancellation(
                lambda: self._complete_responses(
                    messages,
                    tools,
                    cancel_requested=cancel_requested,
                ),
                cancel_requested=cancel_requested,
            )
        return self._openai_provider.complete_with_cancel(
            messages,
            tools,
            cancel_requested=cancel_requested,
        )

    @override
    def close(self) -> None:
        self._openai_provider.close()
        if self._owns_client:
            self._client.close()

    def _chat_reasoning_effort(self) -> str | None:
        effort = self.config.reasoning_effort
        return None if effort == "thinking" else effort

    def _sync_openai_config(self) -> None:
        self._openai_provider.config.model = self.config.model
        self._openai_provider.config.max_tokens = _max_output_tokens(self.config.model)
        self._openai_provider.config.reasoning_effort = self._chat_reasoning_effort()

    def _complete_responses(
        self,
        messages: list[Message],
        tools: list[dict[str, object]],
        *,
        cancel_requested: Callable[[], bool],
    ) -> Message:
        request_config = ResponsesRequestConfig(
            client=self._client,
            url=f"{self.config.base_url}/responses",
            api_key=self.config.api_key,
            provider_name=PROVIDER_NAME,
            model=self.config.upstream_model(self.config.model),
            reasoning_effort=self.config.reasoning_effort,
            max_output_tokens=_max_output_tokens(self.config.model),
            max_retries=self.config.max_retries,
            retry_backoff_seconds=self.config.retry_backoff_seconds,
            max_retry_backoff_seconds=self.config.max_retry_backoff_seconds,
            request_headers={"x-opencode-session": self.config.session_id},
            get_client=lambda: self._client,
            reset_client=self._reset_responses_client_for_retry,
        )
        return complete_response(
            request_config,
            messages,
            tools,
            cancel_requested=cancel_requested,
            sleep=self._sleep,
        )

    def _reset_responses_client_for_retry(self) -> None:
        """Recreate owned Responses transport after a transient network error."""
        if not self._owns_client:
            return
        self._client.close()
        self._client = self._new_client()
