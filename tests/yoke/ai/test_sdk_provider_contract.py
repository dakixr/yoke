from __future__ import annotations

import pytest

from yoke.agent.models import Message
from yoke.ai import complete
from yoke.ai.providers.base import ProviderIdentity, provider_identity
from yoke.ai.sdk.agent import Agent


class _CompleteOnly:
    def complete(
        self, messages: list[Message], tools: list[dict[str, object]]
    ) -> Message:
        return Message.assistant("done")


def test_agent_rejects_incomplete_provider_with_clear_error() -> None:
    with pytest.raises(TypeError, match="ProviderDefaults"):
        Agent(provider=_CompleteOnly())  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]


def test_direct_completion_accepts_complete_only_provider() -> None:
    provider = _CompleteOnly()
    assert complete("hello", provider=provider).output == "done"
    assert provider_identity(provider) == ProviderIdentity(
        name="unknown", model=None, reasoning_effort=None
    )
