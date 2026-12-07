from __future__ import annotations

from pathlib import Path
from typing import override

from yoke.agent.context import ContextManager
from yoke.agent.loop import RuntimeAgent
from yoke.agent.models import Message
from yoke.ai.providers.base import ProviderDefaults
from yoke.ai.providers.codex.subscription import (
    register_provider as register_subscription_provider,
)
from yoke.ai.providers.codex.websocket.config import register_provider
from yoke.ai.providers.plugins import ProviderPluginContext


def provider_context(
    home: Path, session_id: str = "session-123"
) -> ProviderPluginContext:
    return ProviderPluginContext(
        name="codex",
        home=home,
        env={},
        model="gpt-5.6-sol",
        session_id=session_id,
    )


def test_codex_provider_cache_key_is_sticky_across_session_resume(
    tmp_path: Path,
) -> None:
    context = provider_context(tmp_path)
    first = register_subscription_provider(context)
    resumed = register_subscription_provider(context)
    other_context = provider_context(tmp_path, session_id="session-456")
    other = register_subscription_provider(other_context)
    try:
        assert first._prompt_cache_key == resumed._prompt_cache_key
        assert first._prompt_cache_key != other._prompt_cache_key
    finally:
        first.close()
        resumed.close()
        other.close()


def test_codex_websockets_uses_context_session_for_cache_key(tmp_path: Path) -> None:
    context = provider_context(tmp_path)
    first = register_provider(context)
    resumed = register_provider(context)
    other_context = provider_context(tmp_path, session_id="session-456")
    other = register_provider(other_context)
    try:
        assert first._prompt_cache_key == resumed._prompt_cache_key
        assert first._prompt_cache_key != other._prompt_cache_key
    finally:
        first.close()
        resumed.close()
        other.close()


def test_runtime_starts_one_provider_turn_per_run() -> None:
    class TurnAwareProvider(ProviderDefaults):
        starts = 0

        @override
        def start_turn(self) -> None:
            self.starts += 1

        def complete(
            self, messages: list[Message], tools: list[dict[str, object]]
        ) -> Message:
            del messages, tools
            return Message.assistant("done")

    provider = TurnAwareProvider()
    agent = RuntimeAgent(
        provider=provider,
        tools=[],
        context_manager=ContextManager(instructions=[Message.system("system")]),
    )

    agent.run("one")
    agent.run("two")

    assert provider.starts == 2
    agent.close()
