"""OpenCode Go streaming chat transport behind the existing completion API."""

from __future__ import annotations

from collections.abc import Callable
from typing import override

import httpx

from yoke.agent.message_sanitizer import sanitize_json_surrogates
from yoke.agent.models import Message
from yoke.ai.providers.base import ProviderCancelledError, ProviderError
from yoke.ai.providers.http_retry import (
    StreamProgress,
    response_error,
    should_retry_request_error,
)
from yoke.ai.providers.openai_compat.content import (
    normalize_openai_request_messages,
    serialize_message_for_openai,
)
from yoke.ai.providers.openai_compat.events import emit_recovery_event
from yoke.ai.providers.openai_compat.provider import (
    OpenAICompatibleConfig,
    OpenAICompatibleProvider,
)
from yoke.ai.providers.openai_compat.streaming import (
    ChatSSEOptions,
    parse_chat_sse_response,
)


class GoChatProvider(OpenAICompatibleProvider):
    """Keep Go's wire protocol out of the shared OpenAI-compatible provider."""

    _timeout_as_request_error = True

    def __init__(
        self,
        config: OpenAICompatibleConfig,
        *,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] | None = None,
        upstream_model: Callable[[str], str] = lambda model_id: model_id,
    ) -> None:
        super().__init__(config, http_client=http_client, sleep=sleep)
        self._upstream_model = upstream_model

    def _build_payload(
        self, messages: list[Message], tools: list[dict[str, object]]
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "model": self._upstream_model(self.config.model),
            "messages": [
                serialize_message_for_openai(message)
                for message in normalize_openai_request_messages(messages)
            ],
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            payload.update(tools=tools, tool_choice="auto")
        if self.config.max_tokens is not None:
            payload["max_tokens"] = self.config.max_tokens
        if self.config.reasoning_effort:
            payload["reasoning_effort"] = self.config.reasoning_effort
        return sanitize_json_surrogates(payload)

    @override
    def _complete_impl(
        self,
        messages: list[Message],
        tools: list[dict[str, object]],
        *,
        cancel_requested: Callable[[], bool],
    ) -> Message:
        payload = self._build_payload(messages, tools)
        sse_options = ChatSSEOptions(
            provider_name="opencode-go",
            model_id=self.config.model,
            label="OpenCode Go",
            strict=True,
        )

        def attempt(number: int) -> Message:
            progress: StreamProgress | None = None
            try:
                with self._client.get_client().stream(
                    "POST",
                    self._chat_completions_url(),
                    json=payload,
                    headers=self._headers,
                ) as response:
                    error = response_error(response)
                    if error is not None:
                        raise error
                    progress = StreamProgress(response)
                    message = parse_chat_sse_response(
                        response,
                        options=sse_options,
                        cancel_requested=cancel_requested,
                    )
                    emit_recovery_event(
                        provider_name=self.provider_name,
                        model_id=self.config.model,
                        attempts=number,
                    )
                    return message
            except httpx.HTTPError as exc:
                raise self._map_http_error(
                    exc, progress=progress, cancel_requested=cancel_requested
                ) from exc

        return self._run_request(attempt, cancel_requested=cancel_requested)

    def _map_http_error(
        self,
        exc: httpx.HTTPError,
        *,
        progress: StreamProgress | None,
        cancel_requested: Callable[[], bool],
    ) -> Exception:
        if cancel_requested():
            return ProviderCancelledError()
        if (progress is not None and progress.started) or isinstance(
            exc, httpx.ReadTimeout
        ):
            return ProviderError("OpenCode Go stream interrupted.")
        if isinstance(exc, httpx.RequestError) and should_retry_request_error(exc):
            return exc
        return ProviderError("OpenCode Go connection failed.")
