"""Native Z.AI provider transport."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import override

import httpx

from yoke._tls import tls_verification_enabled
from yoke.agent.models import Message
from yoke.ai.providers.base import (
    BaseProvider,
    ProviderCancelledError,
    ProviderError,
    ProviderModelInfo,
)
from yoke.ai.providers.http_retry import (
    HTTPRetryPolicy,
    RetryDecision,
    StreamProgress,
    response_error,
    run_with_retry,
)
from yoke.ai.providers.model_selection import (
    ModelCatalogMixin,
    set_config_model_from_catalog,
)
from yoke.ai.providers.openai_compat.streaming import (
    ChatSSEOptions,
    parse_chat_sse_response,
)
from yoke.ai.providers.zai.models import (
    MODEL_CATALOG,
    PROVIDER_NAME,
    ZAIConfig,
    _thinking_config,
)
from yoke.ai.providers.zai.recovery import ZAIMessageRecovery


class ZAIProvider(
    ModelCatalogMixin[ZAIConfig],
    BaseProvider[ZAIConfig, httpx.Client],
):
    """Provider for Z.AI's coding chat-completions API."""

    provider_name = PROVIDER_NAME
    supports_image_inputs = False
    max_images_per_message = None

    def __init__(
        self,
        config: ZAIConfig,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.config = config
        set_config_model_from_catalog(
            self.config,
            MODEL_CATALOG,
            provider_name=PROVIDER_NAME,
            model_id=self.config.model,
            reasoning_effort=self.config.reasoning_effort,
        )
        self._recovery = ZAIMessageRecovery(self.config)
        self._owns_client = http_client is None
        self._sleep = sleep or time.sleep
        self._client = http_client or self._new_client()

    @override
    def _new_client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.config.base_url.rstrip("/"),
            timeout=httpx.Timeout(
                self.config.total_timeout_seconds,
                connect=self.config.connect_timeout_seconds,
            ),
            headers={
                "Authorization": f"Bearer {self.config.api_key}",
                "Content-Type": "application/json",
                "Connection": "close",
            },
            verify=tls_verification_enabled(),
        )

    @override
    def _fork_client(self) -> httpx.Client | None:
        return None if self._owns_client else self._client

    @override
    def list_models(self) -> list[ProviderModelInfo]:
        return [model.model_copy(deep=True) for model in MODEL_CATALOG]

    def _build_payload(
        self, messages: list[Message], tools: list[dict[str, object]]
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "model": self.config.model,
            "messages": [
                self._recovery.message_to_api_dict(message) for message in messages
            ],
            "stream": True,
        }
        thinking = _thinking_config(self.config.model, self.config.reasoning_effort)
        if thinking is not None:
            payload["thinking"] = thinking
        payload["reasoning_effort"] = self.config.reasoning_effort
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        return payload

    def _retry_policy(self) -> HTTPRetryPolicy:
        return HTTPRetryPolicy(
            provider_name=self.provider_name,
            model=self.config.model,
            max_retries=self.config.max_retries,
            backoff=self.config.retry_backoff_seconds,
            maximum=self.config.max_retry_backoff_seconds,
            prefix="ZAI",
            retry_request_errors=False,
            cap_retry_after=False,
            emit_retry_events=False,
        )

    @override
    def _complete_impl(
        self,
        messages: list[Message],
        tools: list[dict[str, object]],
        *,
        cancel_requested: Callable[[], bool],
    ) -> Message:
        prepared_messages = self._recovery.prepare_messages(messages)
        payload = self._build_payload(prepared_messages, tools)
        stream_timeout = httpx.Timeout(
            self.config.read_idle_timeout_seconds,
            connect=self.config.connect_timeout_seconds,
        )
        endpoint = f"{self.config.base_url.rstrip('/')}/chat/completions"
        sse_options = ChatSSEOptions(
            provider_name=PROVIDER_NAME,
            model_id=self.config.model,
            label="ZAI",
            strict=False,
            reject_empty=True,
        )
        policy = self._retry_policy()
        attempted_recovery = False
        progress: StreamProgress | None = None

        def attempt(number: int) -> Message:
            nonlocal progress
            progress = None
            with self._client.stream(
                "POST", endpoint, json=payload, timeout=stream_timeout
            ) as response:
                error = response_error(
                    response,
                    prefix="ZAI",
                    exhausted_attempts=number + 1
                    if number >= self.config.max_retries
                    else None,
                )
                if error is not None:
                    raise error
                progress = StreamProgress(response)
                return parse_chat_sse_response(
                    response,
                    options=sse_options,
                    cancel_requested=cancel_requested,
                )

        def classify(error: Exception, number: int) -> RetryDecision:
            nonlocal attempted_recovery, prepared_messages
            if isinstance(error, httpx.TimeoutException):
                if cancel_requested():
                    return RetryDecision(ProviderCancelledError())
                if progress is not None and progress.started:
                    return RetryDecision(
                        ProviderError(
                            "ZAI stream interrupted after response bytes were received."
                        )
                    )
                if number >= self.config.max_retries:
                    return RetryDecision(
                        ProviderError(
                            f"ZAI request timed out after {number + 1} attempts."
                        )
                    )
            if not attempted_recovery and isinstance(error, ProviderError):
                decision = self._maybe_recover_messages(
                    error, prepared_messages, payload
                )
                if decision is not None:
                    attempted_recovery = True
                    prepared_messages = decision[1]
                    return decision[0]
            return policy.classify(error, number, cancel_requested=cancel_requested)

        return run_with_retry(
            attempt,
            classify,
            max_retries=self.config.max_retries,
            max_recoveries=1,
            cancel_requested=cancel_requested,
            sleep=self._sleep,
        )

    def _maybe_recover_messages(
        self,
        error: ProviderError,
        prepared_messages: list[Message],
        payload: dict[str, object],
    ) -> tuple[RetryDecision, list[Message]] | None:
        if error.status_code is None:
            return None
        detail = str(error).removeprefix("ZAI request failed: ")
        if not self._recovery.looks_like_illegal_messages_error(detail):
            return None
        self._recovery.log_debug_event(
            "illegal_messages_error",
            detail=detail,
            messages=[message.to_api_dict() for message in prepared_messages],
        )
        recovered = self._recovery.recover_illegal_messages(prepared_messages)
        if recovered == prepared_messages:
            return None

        def apply_recovery() -> None:
            self._recovery.log_debug_event(
                "illegal_messages_recovery",
                detail=detail,
                messages=[message.to_api_dict() for message in recovered],
            )
            payload["messages"] = [
                self._recovery.message_to_api_dict(message) for message in recovered
            ]

        return (
            RetryDecision(error, 0.0, recover=True, before_retry=apply_recovery),
            recovered,
        )
