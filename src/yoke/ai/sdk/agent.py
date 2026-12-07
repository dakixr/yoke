"""Public SDK Agent facade."""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import Self
from uuid import uuid4

from yoke._json import JsonObject
from yoke.agent.loop.agent import RuntimeAgent
from yoke.agent.loop.types import (
    AfterToolCallHook,
    AgentEventHandler,
    BeforeToolCallHook,
    StopRequested,
)
from yoke.agent.models import AgentContext, ConversationEntry, Message
from yoke.agent.persistence import (
    restore_agent_state,
    save_agent_state,
    write_agent_state_snapshot,
)
from yoke.agent.state import capture_agent_state
from yoke.agent_runs.context import consume_batch_run_id, current_binding
from yoke.ai.providers.base import Provider
from yoke.ai.providers.usage_context import (
    UsageAttribution,
    resolve_usage_attribution,
    usage_metric_context,
)
from yoke.ai.sdk.async_support import drain_worker, run_sync_cooperatively
from yoke.ai.sdk.defaults import default_coding_agent_config
from yoke.ai.sdk.observability import AgentObserver
from yoke.ai.sdk.prompt_runner import PromptHost, PromptRequest, run_agent_prompt
from yoke.ai.sdk.tracking import (
    CloseAttempt,
    ProviderLease,
    RunAuthority,
    fork_ownership,
    track_prompt,
)
from yoke.ai.sdk.types import AgentResult, Image, RunConfig


class Agent:
    """Public SDK facade for stateful agent prompting and durable snapshots."""

    def __init__(
        self,
        *,
        provider: Provider,
        config: RunConfig | None = None,
        state_path: str | os.PathLike[str] | None = None,
        autosave: bool = False,
        observer: AgentObserver | None = None,
    ) -> None:
        """Create a public SDK agent."""
        from yoke.ai.sdk.runtime import build_runtime_agent

        if not isinstance(provider, Provider):
            raise TypeError(
                f"{type(provider).__name__} does not implement the Provider "
                "protocol. Subclass yoke.ai.providers.base.ProviderDefaults and "
                "implement complete()."
            )
        if autosave and state_path is None:
            raise ValueError("autosave=True requires state_path.")
        resolved_config = (
            config if config is not None else default_coding_agent_config()
        )
        root = Path(resolved_config.root).resolve()
        resolved_state_path = _normalize_state_path(state_path)
        usage_attribution = resolve_usage_attribution(
            root_session_id=resolved_config.root_session_id,
            parent_run_id=resolved_config.parent_run_id,
            inherit=resolved_config.inherit_usage_attribution,
        )
        run_host = RunAuthority()
        provider_lease = ProviderLease.claim(provider)
        runtime: RuntimeAgent | None = None
        try:
            self._init_fields(
                provider=provider,
                config=resolved_config,
                root=root,
                state_path=resolved_state_path,
                autosave=autosave,
                observer=observer,
                provider_lease=provider_lease,
                run_host=run_host,
                usage_attribution=usage_attribution,
            )
            runtime = build_runtime_agent(
                provider=provider, config=resolved_config, root=root
            )
            self._runtime = runtime
            if resolved_state_path is not None and resolved_state_path.exists():
                restore_agent_state(runtime, resolved_state_path)
            self._run_host = RunAuthority(current_binding())
        except BaseException:
            try:
                if runtime is not None:
                    runtime.close()
            finally:
                try:
                    run_host.close()
                finally:
                    provider_lease.release()
            raise

    def _init_fields(
        self,
        *,
        provider: Provider,
        config: RunConfig,
        root: Path,
        state_path: Path | None,
        autosave: bool,
        observer: AgentObserver | None,
        provider_lease: ProviderLease,
        run_host: RunAuthority,
        usage_attribution: UsageAttribution,
    ) -> None:
        self.provider = provider
        self._agent_id = uuid4().hex
        self._run_host = run_host
        self._provider_lease = provider_lease
        self.config = config
        self._usage_attribution = usage_attribution
        self.root = root
        self._state_path = state_path
        self._autosave = autosave
        self.observer = observer
        self._prompt_lock = threading.RLock()
        self._async_prompt_lock: asyncio.Lock | None = None
        self._async_loop: asyncio.AbstractEventLoop | None = None
        self._async_loop_lock = threading.Lock()
        self._prompt_owner: int | None = None
        self._state_lock = threading.Lock()
        self._close_attempt: CloseAttempt | None = None
        self._closing = False
        self._closed = False

    def _attach_fork_state(
        self,
        *,
        source: Agent,
        runtime: RuntimeAgent,
        provider_lease: ProviderLease,
        run_host: RunAuthority,
    ) -> None:
        self._init_fields(
            provider=runtime.provider,
            config=source.config,
            root=source.root,
            state_path=None,
            autosave=False,
            observer=source.observer,
            provider_lease=provider_lease,
            run_host=run_host,
            usage_attribution=source._usage_attribution,
        )
        self._runtime = runtime

    @classmethod
    def load(
        cls,
        path: str | os.PathLike[str],
        *,
        provider: Provider,
        config: RunConfig | None = None,
        autosave: bool = False,
        strict: bool = True,
        observer: AgentObserver | None = None,
    ) -> Agent:
        """Create an agent by loading durable state from a snapshot file."""
        agent = cls(provider=provider, config=config, observer=observer)
        try:
            agent.restore(path, strict=strict)
        except BaseException:
            agent.close()
            raise
        agent._configure_persistence(_normalize_state_path(path), autosave)
        return agent

    def _configure_persistence(self, state_path: Path | None, autosave: bool) -> None:
        self._state_path = state_path
        self._autosave = autosave

    @property
    def agent_id(self) -> str:
        """Return this SDK instance's identity, independent of saved conversations."""
        return self._agent_id

    @property
    def state_path(self) -> Path | None:
        """Return the durable state path bound to this agent, if any."""
        with self._prompt_lock:
            return self._state_path

    @property
    def autosave(self) -> bool:
        """Return whether this agent saves after each successful prompt."""
        return self._autosave

    @property
    def messages(self) -> list[Message]:
        """Return the current transcript messages."""
        with self._prompt_lock:
            return [message.model_copy(deep=True) for message in self._runtime.messages]

    @property
    def conversation_entries(self) -> list[ConversationEntry]:
        """Return the structured conversation log."""
        with self._prompt_lock:
            return [
                entry.model_copy(deep=True)
                for entry in self._runtime.conversation_entries
            ]

    @property
    def has_state(self) -> bool:
        """Return whether the agent has conversation state."""
        with self._prompt_lock:
            return self._runtime.has_state

    def save(
        self,
        path: str | os.PathLike[str] | None = None,
        *,
        metadata: JsonObject | None = None,
        atomic: bool = True,
    ) -> Path:
        """Save the current portable agent state to a durable snapshot file."""
        with self._prompt_lock:
            self._ensure_open()
            self._ensure_not_prompt_callback("save")
            target = (
                _normalize_state_path(path) if path is not None else self._state_path
            )
            if target is None:
                raise ValueError("Agent.save() requires a path or bound state_path.")
            return self._save_unlocked(target, metadata=metadata, atomic=atomic)

    def restore(
        self,
        path: str | os.PathLike[str],
        *,
        strict: bool = True,
    ) -> Self:
        """Replace this agent's portable state from a durable snapshot file."""
        target = _normalize_state_path(path)
        if target is None:
            raise ValueError("Agent.restore() requires a path.")
        with self._prompt_lock:
            self._ensure_open()
            self._ensure_not_prompt_callback("restore")
            restore_agent_state(self._runtime, target, strict=strict)
            self._state_path = target
            return self

    def reset(self) -> None:
        """Clear conversation state while keeping runtime configuration."""
        with self._prompt_lock:
            self._ensure_open()
            self._ensure_not_prompt_callback("reset")
            self._runtime.reset()

    def close(self) -> None:
        """Release provider and tool resources owned by this agent."""
        if self._prompt_owner == threading.get_ident():
            raise RuntimeError("Cannot close an agent from its prompt callback")
        attempt, owns_attempt = self._claim_close_attempt()
        if attempt is None:
            return
        if not owns_attempt:
            if attempt.owner_thread_id != threading.get_ident():
                attempt.wait()
            return
        error, runtime_terminal = self._execute_close()
        with self._state_lock:
            self._closed = runtime_terminal
            self._closing = not runtime_terminal
            self._close_attempt = None
            attempt.finish(error)
        if error is not None:
            raise error

    def _claim_close_attempt(self) -> tuple[CloseAttempt | None, bool]:
        with self._state_lock:
            if self._closed:
                return None, False
            if self._close_attempt is not None:
                return self._close_attempt, False
            attempt = CloseAttempt()
            self._close_attempt = attempt
            self._closing = True
            return attempt, True

    def _execute_close(self) -> tuple[BaseException | None, bool]:
        error: BaseException | None = None
        runtime_terminal = False
        try:
            with self._prompt_lock:
                try:
                    self._runtime.close()
                except BaseException as exc:  # noqa: BLE001 - close keeps the first failure, including interrupts, and finishes cleanup
                    error = exc
                    runtime_terminal = self._runtime.closed
                else:
                    runtime_terminal = True
                if runtime_terminal:
                    try:
                        self._provider_lease.release()
                    except BaseException as exc:  # noqa: BLE001 - close keeps the first failure, including interrupts, and finishes cleanup
                        if error is None:
                            error = exc
                    finally:
                        self._run_host.close()
        except BaseException as exc:  # noqa: BLE001 - close keeps the first failure, including interrupts, and finishes cleanup
            if error is None:
                error = exc
        return error, runtime_terminal

    @property
    def closed(self) -> bool:
        """Return whether this agent has released its resources."""
        with self._state_lock:
            return self._closed

    async def aclose(self) -> None:
        """Release owned resources without blocking the event loop."""
        if self._prompt_owner == threading.get_ident():
            raise RuntimeError("Cannot close an agent from its prompt callback")
        with self._state_lock:
            attempt = self._close_attempt
            if attempt is not None and attempt.owner_thread_id == threading.get_ident():
                return
        worker = asyncio.create_task(asyncio.to_thread(self.close))
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            await drain_worker(worker)
            raise

    async def __aenter__(self) -> Agent:
        """Return this agent from an async context manager."""
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        exc: BaseException | None,
        _traceback: object | None,
    ) -> None:
        """Close this agent when leaving an async context manager."""
        await self.aclose()

    def fork(self) -> Agent:
        """Fork state while preventing duplicate shared-provider ownership."""
        with self._prompt_lock:
            self._ensure_open()
            self._ensure_not_prompt_callback("fork")
            runtime = self._runtime.fork(isolate_provider=True)
            with fork_ownership(
                source_host=self._run_host,
                runtime=runtime,
            ) as (provider_lease, run_host):
                forked: Agent = object.__new__(Agent)
                forked._attach_fork_state(
                    source=self,
                    runtime=runtime,
                    provider_lease=provider_lease,
                    run_host=run_host,
                )
                return forked

    def prompt[StructuredT](
        self,
        prompt: str,
        *,
        images: Sequence[Image | str | Path] = (),
        image_urls: Sequence[str] = (),
        output_type: type[StructuredT] | None = None,
        on_event: AgentEventHandler | None = None,
        observer: AgentObserver | None = None,
        stop_requested: StopRequested | None = None,
        before_tool_call: BeforeToolCallHook | None = None,
        after_tool_call: AfterToolCallHook | None = None,
    ) -> AgentResult[StructuredT]:
        """Prompt the agent through the runtime SDK flow."""
        request = PromptRequest(
            prompt=prompt,
            images=images,
            image_urls=image_urls,
            output_type=output_type,
            on_event=on_event,
            observer=observer,
            stop_requested=stop_requested,
            before_tool_call=before_tool_call,
            after_tool_call=after_tool_call,
        )
        host = PromptHost(
            runtime=self._runtime,
            observer=self.observer,
            autosave=self._autosave,
            save_final=self._autosave_final_unlocked,
            save_checkpoint=self._autosave_checkpoint_unlocked,
            track=lambda: track_prompt(self, self._run_host),
        )
        with self._prompt_lock:
            self._ensure_open()
            if self._prompt_owner is not None:
                raise RuntimeError("Recursive prompts on one agent are not supported")
            self._prompt_owner = threading.get_ident()
            try:
                batch_run_id = consume_batch_run_id()
                with usage_metric_context(
                    surface="sdk",
                    sdk_operation="run_many" if batch_run_id is not None else "agent",
                    sdk_run_id=batch_run_id or uuid4().hex,
                    session_id=self._usage_attribution.root_session_id,
                    root_session_id=self._usage_attribution.root_session_id,
                    parent_run_id=self._usage_attribution.parent_run_id,
                ):
                    return run_agent_prompt(host, request)
            finally:
                self._prompt_owner = None

    async def prompt_async[StructuredT](
        self,
        prompt: str,
        *,
        images: Sequence[Image | str | Path] = (),
        image_urls: Sequence[str] = (),
        output_type: type[StructuredT] | None = None,
        on_event: AgentEventHandler | None = None,
        observer: AgentObserver | None = None,
        stop_requested: StopRequested | None = None,
        before_tool_call: BeforeToolCallHook | None = None,
        after_tool_call: AfterToolCallHook | None = None,
        timeout: float | None = None,
    ) -> AgentResult[StructuredT]:
        """Prompt asynchronously with cooperative timeout and cancellation."""
        if timeout is not None and timeout <= 0:
            raise ValueError("timeout must be positive")
        prompt_lock = self._async_lock_for_current_loop()
        cancelled = threading.Event()

        def combined_stop() -> bool:
            return cancelled.is_set() or bool(
                stop_requested is not None and stop_requested()
            )

        call = partial(
            self.prompt,
            prompt,
            images=images,
            image_urls=image_urls,
            output_type=output_type,
            on_event=on_event,
            observer=observer,
            stop_requested=combined_stop,
            before_tool_call=before_tool_call,
            after_tool_call=after_tool_call,
        )
        if timeout is None:
            async with prompt_lock:
                return await run_sync_cooperatively(
                    call, timeout=None, stop_event=cancelled
                )
        async with asyncio.timeout(timeout):
            async with prompt_lock:
                return await run_sync_cooperatively(
                    call, timeout=None, stop_event=cancelled
                )

    def _save_unlocked(
        self,
        target: Path,
        *,
        metadata: JsonObject | None = None,
        atomic: bool = True,
    ) -> Path:
        saved_path = save_agent_state(
            self._runtime, target, metadata=metadata, atomic=atomic
        )
        self._state_path = saved_path
        return saved_path

    def _autosave_final_unlocked(self) -> None:
        if self._state_path is None:
            raise RuntimeError("Autosave agent lost its bound state path")
        self._save_unlocked(self._state_path)

    def _autosave_checkpoint_unlocked(self, context: AgentContext) -> None:
        if not self._autosave:
            return
        if self._state_path is None:
            raise RuntimeError("Autosave agent lost its bound state path")
        state = capture_agent_state(
            self._runtime,
            conversation_entries=context.conversation_log.entries,
        ).model_copy(
            update={
                "active_skills": [
                    skill.model_copy(deep=True) for skill in context.active_skills
                ]
            }
        )
        self._state_path = write_agent_state_snapshot(
            self._state_path, state, atomic=True
        )

    def _async_lock_for_current_loop(self) -> asyncio.Lock:
        """Bind asynchronous use to one event loop."""
        loop = asyncio.get_running_loop()
        with self._async_loop_lock:
            if self._async_loop is None:
                self._async_loop = loop
                self._async_prompt_lock = asyncio.Lock()
            elif self._async_loop is not loop:
                raise RuntimeError("One Agent cannot be used from multiple event loops")
            if self._async_prompt_lock is None:
                raise RuntimeError("Agent async prompt lock was not initialized")
            return self._async_prompt_lock

    def _ensure_open(self) -> None:
        """Reject operations that require resources after closure."""
        with self._state_lock:
            if self._closing or self._closed:
                raise RuntimeError("Agent is closing or closed")

    def _ensure_not_prompt_callback(self, operation: str) -> None:
        """Reject state mutation re-entered from a running prompt callback."""
        if self._prompt_owner == threading.get_ident():
            raise RuntimeError(f"Cannot {operation} an agent from its prompt callback")


def _normalize_state_path(path: str | os.PathLike[str] | None) -> Path | None:
    if path is None:
        return None
    return Path(path).expanduser().resolve()
