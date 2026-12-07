"""Shared request logging and retry classification for Codex HTTP and WebSocket."""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass

from yoke.agent.models import Message
from yoke.ai.providers.base import (
    ProviderError,
    ProviderRateLimitError,
    ProviderServerError,
)
from yoke.ai.providers.codex.subscription.logging import exception_summary
from yoke.ai.providers.http_retry import RetryDecision


@dataclass(slots=True)
class CodexRequestSession:
    """Per-request telemetry and retry helper shared by both Codex transports."""

    request_id: str
    started: float
    metrics: dict[str, object]
    auth_profile: str | None
    log_event: Callable[..., None]
    clock: Callable[[], float] = time.monotonic

    @classmethod
    def start(
        cls,
        *,
        metrics: dict[str, object],
        auth_profile: str | None,
        log_event: Callable[..., None],
        clock: Callable[[], float] = time.monotonic,
    ) -> CodexRequestSession:
        return cls(
            request_id=secrets.token_hex(8),
            started=clock(),
            metrics=metrics,
            auth_profile=auth_profile,
            log_event=log_event,
            clock=clock,
        )

    def duration(self) -> float:
        return round(self.clock() - self.started, 3)

    def log_retry(
        self,
        attempt: int,
        reason: str,
        delay: float,
        *,
        status_code: int | None = None,
        retry_after_used: bool | None = None,
    ) -> None:
        fields: dict[str, object] = {
            "request_id": self.request_id,
            "attempt": attempt,
            "reason": reason,
            "wait_seconds": delay,
            "auth_profile": self.auth_profile,
            **self.metrics,
        }
        if retry_after_used is not None:
            fields["retry_after_used"] = retry_after_used
        if status_code is not None:
            fields["status_code"] = status_code
        self.log_event("request_retry", **fields)

    def log_cancelled(self, attempt: int) -> None:
        self.log_event(
            "request_cancelled",
            request_id=self.request_id,
            attempt=attempt,
            duration_seconds=self.duration(),
            auth_profile=self.auth_profile,
            **self.metrics,
        )

    def log_error(
        self, attempt: int, exc: Exception, *, include_status_code: bool = True
    ) -> None:
        fields: dict[str, object] = {
            "request_id": self.request_id,
            "attempt": attempt,
            "duration_seconds": self.duration(),
            "error": exception_summary(exc),
            "auth_profile": self.auth_profile,
            **self.metrics,
        }
        if include_status_code:
            fields["status_code"] = (
                exc.status_code if isinstance(exc, ProviderError) else None
            )
        self.log_event("request_error", **fields)

    def log_success(
        self,
        event_name: str,
        attempt: int,
        message: Message,
        *,
        extra: dict[str, object] | None = None,
    ) -> None:
        usage = message.usage
        self.log_event(
            event_name,
            request_id=self.request_id,
            attempt=attempt,
            duration_seconds=self.duration(),
            tool_call_count=len(message.tool_calls or []),
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
            total_tokens=usage.total_tokens if usage else None,
            auth_profile=self.auth_profile,
            **(extra or {}),
            **self.metrics,
        )


def compute_codex_delay(
    error: Exception,
    attempt: int,
    *,
    max_retries: int,
    backoff: Callable[[int, float | None], float],
) -> float:
    """Compute retry delay for a Codex attempt within the retry budget."""
    if attempt >= max_retries:
        return 0.0
    retry_after = (
        error.retry_after_seconds if isinstance(error, ProviderRateLimitError) else None
    )
    return backoff(attempt, retry_after)


def make_retry_decision(
    error: Exception,
    delay: float,
    *,
    recover: bool = False,
    before_retry: Callable[[], None] | None = None,
    on_backoff_cancel: Callable[[], None] | None = None,
) -> RetryDecision:
    """Construct a RetryDecision for Codex retry paths."""
    return RetryDecision(
        error,
        delay,
        recover=recover,
        before_retry=before_retry,
        on_backoff_cancel=on_backoff_cancel,
    )


def is_retryable_codex_error(error: Exception) -> bool:
    """Return whether error is a standard retryable Codex rate/server error."""
    return isinstance(error, ProviderRateLimitError | ProviderServerError)
