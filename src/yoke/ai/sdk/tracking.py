"""SDK resource ownership and run tracking isolated from provider payloads."""

from __future__ import annotations

import asyncio
import secrets
import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar

from yoke.agent.loop.types import AgentStoppedError
from yoke.agent.tools.context import resolve_model_identity
from yoke.agent_runs.context import (
    Binding,
    batch_metadata,
    bind_binding,
    current_binding,
)
from yoke.agent_runs.protocol import RegistrationError
from yoke.agent_runs.reclamation import REVOCATIONS, Revocations
from yoke.agent_runs.reporting import Reporter, bind_reporter
from yoke.ai.providers.base import Provider
from yoke.ai.providers.plugin_adapter import provider_backend
from yoke.ai.providers.usage_context import current_usage_metric_context

if TYPE_CHECKING:
    from yoke.agent.loop.agent import RuntimeAgent
    from yoke.ai.sdk.agent import Agent


@dataclass(slots=True)
class CloseAttempt:
    """Completion and error shared by callers joining one close attempt."""

    completed: threading.Event = field(default_factory=threading.Event)
    owner_thread_id: int = field(default_factory=threading.get_ident)
    error: BaseException | None = None

    def finish(self, error: BaseException | None) -> None:
        """Publish this attempt's result to waiting close callers."""
        self.error = error
        self.completed.set()

    def wait(self) -> None:
        """Wait for this attempt and reproduce its failure for the caller."""
        self.completed.wait()
        if self.error is not None:
            raise self.error


class ProviderLease:
    """Reference-count ownership of a provider shared by agent forks."""

    # Reentrant so ``claim`` can add an owner through ``acquire`` while it
    # holds the registry lock.
    _registry_lock = threading.RLock()
    _registry: ClassVar[dict[int, ProviderLease]] = {}

    def __init__(self, provider: Provider, backend: object) -> None:
        self.provider = provider
        self._backend = backend
        self._references = 1
        self._released = False

    @classmethod
    def claim(cls, provider: Provider) -> ProviderLease:
        """Claim shared ownership for one provider identity."""
        backend = provider_backend(provider)
        identity = id(backend)
        with cls._registry_lock:
            existing = cls._registry.get(identity)
            if existing is not None:
                return existing.acquire()
            lease = cls(provider, backend)
            cls._registry[identity] = lease
            return lease

    def acquire(self) -> ProviderLease:
        """Add one owner and return this lease."""
        with self._registry_lock:
            if self._released:
                raise RuntimeError("Cannot acquire a released provider lease")
            self._references += 1
        return self

    def release(self) -> None:
        """Release one owner and close the provider after the final owner."""
        with self._registry_lock:
            if self._released:
                return
            self._references -= 1
            if self._references:
                return
            self._released = True
            identity = id(self._backend)
            if self._registry.get(identity) is self:
                del self._registry[identity]
        self.provider.close()


class RunAuthority:
    """One SDK instance's authority, independent of retained prompt history."""

    def __init__(
        self, host: Binding | None = None, *, revocations: Revocations | None = None
    ) -> None:
        self._revocations = revocations if revocations is not None else REVOCATIONS
        self.binding = host
        self._source = host
        self._owned = False
        self._request_id = secrets.token_urlsafe(24)
        self._ticket = self._revocations.reserve() if host is not None else None
        if host is not None:
            try:
                self.acquire()
            except (RegistrationError, RuntimeError, KeyError):
                pass
            except BaseException:
                self.close()
                raise

    def acquire(self) -> Binding | None:
        """Retry unacknowledged retention before its parent's history expires."""
        if self.binding is not None and not self._owned:
            self.binding = self.binding.retain(request_id=self._request_id)
            self._owned = True
        return self.binding

    def close(self) -> None:
        """Release retained run authority, deferring revocation on transient error."""
        if self._ticket is None:
            return
        ticket, self._ticket = self._ticket, None

        def revoke() -> None:
            if self._source is not None:
                self._source.release_retained(self._request_id)

        try:
            revoke()
        except Exception:  # noqa: BLE001 - revocation failures defer the release for a later retry
            self._revocations.defer(ticket, revoke)
        else:
            self._revocations.release(ticket)


@contextmanager
def fork_ownership(
    *,
    source_host: RunAuthority,
    runtime: RuntimeAgent,
) -> Generator[tuple[ProviderLease, RunAuthority]]:
    """Give a fork its own authority and unwind both resource claims on failure."""
    lease = None
    run_host = None
    try:
        lease = ProviderLease.claim(runtime.provider)
        run_host = RunAuthority(source_host.binding)
        yield lease, run_host
    except BaseException:
        try:
            runtime.close()
        finally:
            try:
                if run_host is not None:
                    run_host.close()
            finally:
                if lease is not None:
                    lease.release()
        raise


@contextmanager
def track_prompt(agent: Agent, run_host: RunAuthority) -> Generator[Reporter | None]:
    """Bind a run-tracking Reporter around one SDK agent prompt."""
    host = current_binding() or run_host.acquire()
    if host is None:
        yield None
        return
    identity = resolve_model_identity(agent.provider)
    reporter = Reporter(
        host,
        {
            "agentId": agent.agent_id,
            "runId": current_usage_metric_context().sdk_run_id,
            "provider": identity.provider_name,
            "model": identity.model_id,
            "name": agent.config.name or identity.model_id or identity.provider_name,
            **batch_metadata(),
        },
    )
    try:
        with bind_reporter(reporter), bind_binding(reporter.binding):
            yield reporter
    except BaseException as exc:
        status = (
            "cancelled"
            if isinstance(
                exc, (AgentStoppedError, asyncio.CancelledError, KeyboardInterrupt)
            )
            else "failed"
        )
        reporter.finish(status, type(exc).__name__)
        raise
