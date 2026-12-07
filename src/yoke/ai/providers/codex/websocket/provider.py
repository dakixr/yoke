"""Codex subscription provider over the Responses WebSocket transport."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Protocol, Self, cast, override, runtime_checkable

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.protocol import State
from websockets.sync.client import connect

from yoke._json import is_json_dict
from yoke.agent.models import Message
from yoke.ai.providers.base import (
    ProviderCancelledError,
    ProviderError,
    ProviderRateLimitError,
    ProviderServerError,
)
from yoke.ai.providers.codex.events import (
    CodexPreviousResponseNotFoundError,
    CodexResponseState,
    build_message,
    extract_turn_state,
    reduce_event,
)
from yoke.ai.providers.codex.response_state import CodexResponseChain
from yoke.ai.providers.codex.subscription import (
    CodexSubscriptionProvider,
    OAuthCredentials,
    is_invalid_oauth_token_error,
    uses_responses_lite,
)
from yoke.ai.providers.codex.subscription.catalog import (
    list_provider_models as list_provider_models,
)
from yoke.ai.providers.codex.subscription.request import request_headers
from yoke.ai.providers.codex.subscription.tokens import parse_codex_selection
from yoke.ai.providers.codex.transport import CodexRequestSession, compute_codex_delay
from yoke.ai.providers.codex.websocket.config import (
    PROVIDER_NAME,
    RESPONSES_LITE_CLIENT_METADATA_KEY,
    RESPONSES_WEBSOCKETS_BETA,
    STALE_WEBSOCKET_CLOSED_MESSAGE,
    WEBSOCKET_REQUEST_TYPE,
    WEBSOCKET_TIMEOUT_MESSAGE,
    CodexConfig,
    CodexWebSocketConnection,
    CodexWebSocketTimeoutError,
    ssl_context_for_websocket_url,
    websocket_url_for_base,
)
from yoke.ai.providers.http_retry import (
    RetryDecision,
    parse_retry_after,
    run_with_retry,
)

from .config import register_provider as register_provider


@runtime_checkable
class _StatefulWebSocket(Protocol):
    """A connection exposing ``websockets``' protocol ``state``."""

    @property
    def state(self) -> State: ...


class CodexProvider(CodexSubscriptionProvider[CodexConfig]):
    _active_auth_profile: str | None
    _last_logged_auth_profile: str | None
    provider_name = PROVIDER_NAME

    def __init__(
        self,
        config: CodexConfig,
        *,
        websocket_factory: Callable[..., CodexWebSocketConnection] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        super().__init__(config, sleep=sleep)
        self._websocket_factory = websocket_factory or cast(
            Callable[..., CodexWebSocketConnection],
            connect,
        )
        self._websocket: CodexWebSocketConnection | None = None
        self._websocket_credentials: OAuthCredentials | None = None
        self._websocket_auth_profile: str | None = None
        self._turn_state: str | None = None
        self._response_chain = CodexResponseChain()
        self._stream_started = False

    @override
    def fork_for_turn(self) -> Self:
        """Clone replayable response state without sharing a live WebSocket."""
        forked = type(self)(
            self.config.model_copy(deep=True),
            websocket_factory=self._websocket_factory,
            sleep=self._sleep,
        )
        forked._prompt_cache_key = self._prompt_cache_key  # noqa: SLF001 - same provider class
        forked._response_chain = self._response_chain.fork_for_new_connection()  # noqa: SLF001 - same provider class
        return forked

    @override
    def complete_with_cancel(
        self,
        messages: list[Message],
        tools: list[dict[str, object]],
        *,
        cancel_requested: Callable[[], bool],
    ) -> Message:
        session = CodexRequestSession.start(
            metrics=self._request_log_metrics(messages, tools),
            auth_profile=self._active_auth_profile,
            log_event=self._log_event,
            clock=lambda: time.monotonic(),
        )
        payload = self._request_payload(messages, tools)
        payload["type"] = WEBSOCKET_REQUEST_TYPE

        def attempt(number: int) -> Message:
            return self._send_websocket_attempt(
                payload, number, session=session, cancel_requested=cancel_requested
            )

        def classify(error: Exception, number: int) -> RetryDecision:
            return self._classify_websocket_error(error, number, session=session)

        return run_with_retry(
            attempt,
            classify,
            max_retries=self.config.max_retries,
            cancel_requested=cancel_requested,
            sleep=self._sleep,
            check_cancel=False,
        )

    def _send_websocket_attempt(
        self,
        payload: dict[str, object],
        attempt: int,
        *,
        session: CodexRequestSession,
        cancel_requested: Callable[[], bool],
    ) -> Message:
        self._stream_started = False
        session.auth_profile = self._active_auth_profile
        websocket = self._fresh_websocket()
        session.auth_profile = self._websocket_auth_profile or self._active_auth_profile
        websocket_payload = self._prepare_websocket_payload(payload)
        continuity_mode = self._response_chain.prepared_mode
        continuity_reason = self._response_chain.prepared_reason
        try:
            websocket.send(json.dumps(websocket_payload, separators=(",", ":")))
        except ConnectionClosed as exc:
            self._close_websocket(clear_credentials=False)
            raise ProviderError(STALE_WEBSOCKET_CLOSED_MESSAGE) from exc
        message = self._consume_websocket_response(
            websocket, cancel_requested=cancel_requested
        )
        self._remember_successful_response(payload, message)
        usage = message.usage
        session.auth_profile = self._active_auth_profile
        session.log_success(
            "request_ok",
            attempt,
            message,
            extra={
                "cached_input_tokens": usage.cached_input_tokens if usage else None,
                "prompt_cache_key_prefix": self._prompt_cache_key[:12],
                "used_previous_response_id": "previous_response_id"
                in websocket_payload,
                "continuity_mode": continuity_mode,
                "continuity_reason": continuity_reason,
            },
        )
        return message

    def _classify_websocket_error(
        self, error: Exception, attempt: int, *, session: CodexRequestSession
    ) -> RetryDecision:
        delay = compute_codex_delay(
            error,
            attempt,
            max_retries=self.config.max_retries,
            backoff=self._backoff_seconds,
        )
        if isinstance(error, ProviderCancelledError):
            self._close_websocket(clear_credentials=False)
            session.log_cancelled(attempt)
            return RetryDecision(error)
        if isinstance(error, CodexWebSocketTimeoutError):
            self._close_websocket(clear_credentials=False)
            if self._stream_started:
                return RetryDecision(
                    ProviderError(
                        "Codex WebSocket timed out after response bytes were received."
                    )
                )
            return self._ws_retry(error, attempt, "websocket_timeout", delay, session)
        if isinstance(error, ProviderRateLimitError):
            self._close_websocket()
            return self._ws_retry(
                error,
                attempt,
                "websocket_rate_limited",
                delay,
                session,
                rotate_account=True,
            )
        if isinstance(error, ProviderServerError):
            self._close_websocket()
            return self._ws_retry(
                error, attempt, "websocket_server_error", delay, session
            )
        return self._classify_websocket_other_error(error, attempt, delay, session)

    def _classify_websocket_other_error(
        self,
        error: Exception,
        attempt: int,
        delay: float,
        session: CodexRequestSession,
    ) -> RetryDecision:
        if isinstance(error, CodexPreviousResponseNotFoundError):
            self._close_websocket(clear_credentials=False)
            self._response_chain.drop_anchor()
            return self._ws_retry(
                error,
                attempt,
                "previous_response_not_found",
                0.0,
                session,
                recover=True,
            )
        if isinstance(error, ProviderError):
            if str(error) == STALE_WEBSOCKET_CLOSED_MESSAGE:
                self._close_websocket(clear_credentials=False)
                return self._ws_retry(
                    error, attempt, "websocket_closed", delay, session
                )
            self._close_websocket()
            if error.status_code == 401 or is_invalid_oauth_token_error(str(error)):
                credentials = self._recover_invalid_oauth_credentials(
                    session=session, attempt=attempt, detail=str(error)
                )
                if credentials is not None and attempt < self.config.max_retries:
                    self._websocket_credentials = credentials
                    return RetryDecision(error, 0.0, recover=True)
            session.log_error(attempt, error)
            return RetryDecision(error)
        self._close_websocket()
        mapped = ProviderError(f"Codex WebSocket request failed: {error}")
        session.log_error(attempt, error, include_status_code=False)
        return RetryDecision(mapped, None if self._stream_started else delay)

    def _ws_retry(
        self,
        error: Exception,
        attempt: int,
        reason: str,
        delay: float,
        session: CodexRequestSession,
        *,
        recover: bool = False,
        rotate_account: bool = False,
    ) -> RetryDecision:
        def before_retry() -> None:
            if rotate_account:
                self._clear_selection_cache()
            session.log_retry(attempt, reason, delay)

        return RetryDecision(error, delay, recover=recover, before_retry=before_retry)

    @override
    def close(self) -> None:
        self._close_websocket()
        self._response_chain.reset()
        super().close()

    @override
    def set_session_id(self, session_id: str) -> None:
        """Switch cache affinity and response chaining to a new session."""
        previous_key = self._prompt_cache_key
        super().set_session_id(session_id)
        if self._prompt_cache_key == previous_key:
            return
        self._close_websocket()
        self._response_chain.reset()

    @override
    def _request_payload(
        self, messages: list[Message], tools: list[dict[str, object]]
    ) -> dict[str, object]:
        payload = super()._request_payload(messages, tools)
        reasoning = payload.get("reasoning")
        if is_json_dict(reasoning):
            reasoning["context"] = "all_turns"
        if not uses_responses_lite(self.config.model):
            return payload
        metadata = payload.get("client_metadata")
        if not is_json_dict(metadata):
            metadata = {}
            payload["client_metadata"] = metadata
        metadata[RESPONSES_LITE_CLIENT_METADATA_KEY] = "true"
        return payload

    def _prepare_websocket_payload(
        self, payload: dict[str, object]
    ) -> dict[str, object]:
        credentials = self._websocket_credentials
        return self._response_chain.prepare(
            payload,
            account_id=credentials.account_id if credentials is not None else None,
            auth_profile=self._websocket_auth_profile,
            selected_auth_profile=self._selected_auth_profile(),
        )

    def _remember_successful_response(
        self, payload: dict[str, object], message: Message
    ) -> None:
        credentials = self._websocket_credentials
        self._response_chain.remember(
            payload,
            message,
            account_id=credentials.account_id if credentials is not None else None,
            auth_profile=self._websocket_auth_profile,
        )

    @override
    def _request_headers(self, credentials: OAuthCredentials) -> dict[str, str]:
        return request_headers(
            credentials,
            config=self.config,
            prompt_cache_key=self._prompt_cache_key,
            turn_state=self._turn_state,
            beta_header=RESPONSES_WEBSOCKETS_BETA,
            include_account_id=not self.config.api_key,
            accept_sse=False,
            include_responses_lite_header=False,
        )

    @override
    def _fresh_credentials(self) -> OAuthCredentials:
        if self.config.api_key:
            self._active_auth_profile = "api-key"
            self._log_auth_profile_change("env", "api-key")
            return OAuthCredentials(
                access=self.config.api_key,
                refresh="api-key",
                expires=int((time.time() + 365 * 24 * 60 * 60) * 1000),
                account_id="api-key",
            )
        return super()._fresh_credentials()

    @override
    def _recover_invalid_oauth_credentials(
        self,
        *,
        session: CodexRequestSession,
        attempt: int,
        detail: str,
    ) -> OAuthCredentials | None:
        if self.config.api_key:
            self._log_event(
                "auth_invalidated",
                request_id=session.request_id,
                attempt=attempt,
                auth_profile=session.auth_profile,
                detail=detail,
                **session.metrics,
            )
            raise ProviderError("Codex API key was rejected. Check YOKE_CODEX_API_KEY.")
        return super()._recover_invalid_oauth_credentials(
            session=session, attempt=attempt, detail=detail
        )

    @override
    def _responses_url(self) -> str:
        return websocket_url_for_base(self.config.base_url)

    @override
    def _request_log_metrics(
        self, messages: list[Message], tools: list[dict[str, object]]
    ) -> dict[str, object]:
        metrics = super()._request_log_metrics(messages, tools)
        metrics["transport"] = "websocket"
        return metrics

    def _fresh_websocket(self) -> CodexWebSocketConnection:
        if self._websocket is not None and not self._websocket_closed(self._websocket):
            return self._websocket
        if self._websocket is not None:
            self._close_websocket(clear_credentials=False)
        credentials = self._valid_websocket_credentials() or self._fresh_credentials()
        self._websocket_credentials = credentials
        self._websocket_auth_profile = self._active_auth_profile
        try:
            websocket = self._websocket_factory(
                self._responses_url(),
                additional_headers=self._request_headers(credentials),
                open_timeout=self.config.timeout_seconds,
                close_timeout=min(self.config.timeout_seconds, 10),
                ping_interval=self.config.websocket_ping_interval_seconds,
                ping_timeout=self.config.websocket_ping_timeout_seconds,
                ssl=ssl_context_for_websocket_url(self._responses_url()),
            )
            self._websocket = websocket
            return websocket
        except InvalidStatus as exc:
            raise map_websocket_status_error(exc) from exc
        except Exception as exc:
            raise ProviderError(f"Codex WebSocket connection failed: {exc}") from exc

    def _websocket_closed(self, websocket: CodexWebSocketConnection) -> bool:
        if not isinstance(websocket, _StatefulWebSocket):
            return False
        return websocket.state in {State.CLOSING, State.CLOSED}

    def _valid_websocket_credentials(self) -> OAuthCredentials | None:
        credentials = self._websocket_credentials
        if credentials is None:
            return None
        selected_auth_profile = self._selected_auth_profile()
        if self.config.accounts_dir.expanduser().exists() and (
            selected_auth_profile is None
            or self._websocket_auth_profile != selected_auth_profile
        ):
            return None
        if credentials.expires - int(time.time() * 1000) <= 60_000:
            return None
        return credentials

    def _selected_auth_profile(self) -> str | None:
        if not self.config.accounts_dir.expanduser().exists():
            return None
        try:
            payload = json.loads(
                self.config.selection_path.expanduser().read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError):
            return None
        selection = parse_codex_selection(payload)
        selected = selection.get("selected_profile")
        selected_at = selection.get("selected_at")
        if selected is None or selected_at is None:
            return None
        if time.time() - selected_at > self.config.selection_ttl_seconds:
            return None
        return selected

    def _consume_websocket_response(
        self,
        websocket: CodexWebSocketConnection,
        *,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> Message:
        state = CodexResponseState(text_parts=[], function_calls={})
        self._response_chain.clear_staged_response()
        deadline = time.monotonic() + self.config.timeout_seconds
        while True:
            raw = self._recv_websocket_frame(
                websocket, deadline=deadline, cancel_requested=cancel_requested
            )
            if raw is None:
                continue
            deadline = time.monotonic() + self.config.timeout_seconds
            event = _decode_ws_event(raw)
            if event is None:
                continue
            if (turn_state := extract_turn_state(event)) is not None:
                self._turn_state = turn_state
            reduce_event(event, state)
            if event.get("type") in {"response.completed", "response.done"}:
                message = build_message(
                    state,
                    provider_name=self.provider_name,
                    model_id=self.config.model,
                )
                self._response_chain.stage_response(
                    response_id=state.response_id,
                    output_items=state.output_items,
                )
                return message

    def _recv_websocket_frame(
        self,
        websocket: CodexWebSocketConnection,
        *,
        deadline: float,
        cancel_requested: Callable[[], bool] | None,
    ) -> str | None:
        if cancel_requested is not None and cancel_requested():
            raise ProviderCancelledError()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CodexWebSocketTimeoutError(WEBSOCKET_TIMEOUT_MESSAGE)
        try:
            raw = websocket.recv(timeout=min(0.1, remaining))
        except TimeoutError as exc:
            if time.monotonic() < deadline:
                return None
            raise CodexWebSocketTimeoutError(WEBSOCKET_TIMEOUT_MESSAGE) from exc
        except ConnectionClosed as exc:
            self._close_websocket(clear_credentials=False)
            raise ProviderError(STALE_WEBSOCKET_CLOSED_MESSAGE) from exc
        if raw:
            self._stream_started = True
        if isinstance(raw, bytes):
            return raw.decode("utf-8")
        return raw if isinstance(raw, str) else None

    def _close_websocket(self, *, clear_credentials: bool = True) -> None:
        websocket = self._websocket
        self._websocket = None
        self._response_chain.drop_anchor()
        if clear_credentials:
            self._websocket_credentials = None
            self._websocket_auth_profile = None
            self._turn_state = None
        if websocket is None:
            return
        try:
            websocket.close()
        except Exception:  # noqa: BLE001 - best-effort close of a discarded websocket
            return


def _decode_ws_event(raw: str) -> dict[str, object] | None:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if is_json_dict(parsed) else None


def map_websocket_status_error(exc: InvalidStatus) -> ProviderError:
    """Translate a rejected WebSocket handshake HTTP status to ProviderError."""
    status_code = exc.response.status_code
    message = f"Codex WebSocket handshake failed: {exc}"
    if status_code == 429:
        return ProviderRateLimitError(
            message,
            retry_after_seconds=parse_retry_after(
                exc.response.headers.get("retry-after")
            ),
        )
    if status_code in {500, 502, 503, 504}:
        return ProviderServerError(message, status_code=status_code)
    return ProviderError(
        message, status_code=status_code if isinstance(status_code, int) else None
    )
