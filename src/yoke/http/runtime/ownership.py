"""Terminal-close checks for short-lived HTTP-owned agents."""

from __future__ import annotations

from yoke.agent.loop.agent import RuntimeAgent
from yoke.ai.providers.base import Provider
from yoke.ai.providers.plugin_adapter import provider_backend
from yoke.http.runtime.cleanup import close_agent_object, close_provider_object
from yoke.http.runtime.reaper import retire_resource


class _OwnedAgentClose:
    def __init__(
        self,
        agent: RuntimeAgent,
        *,
        surviving_provider: Provider | None,
        description: str,
    ) -> None:
        self.agent = agent
        self.provider: Provider | None = agent.provider
        self.description = description
        self.agent_terminal = False
        self.provider_terminal = surviving_provider is not None and (
            provider_backend(agent.provider) is provider_backend(surviving_provider)
        )
        self.failures = 0

    def attempt(self) -> bool:
        """Run one cleanup attempt and report whether ownership may be dropped."""
        if not self.agent_terminal:
            self.agent_terminal = close_agent_object(
                self.agent, label=self.description, log_failure=self.failures == 0
            )
            if not self.agent_terminal:
                self.failures += 1
                return False
        if self.provider_terminal or self.provider is None:
            return True
        self.provider_terminal = close_provider_object(
            self.provider, label=self.description, log_failure=self.failures == 0
        )
        if not self.provider_terminal:
            self.failures += 1
            return False
        return True


def close_owned_agent(
    agent: RuntimeAgent | None,
    *,
    surviving_provider: Provider | None = None,
    description: str = "HTTP-owned agent",
) -> bool:
    """Close now when possible, or transfer retained ownership to the reaper."""
    if agent is None:
        return True
    cleanup = _OwnedAgentClose(
        agent,
        surviving_provider=surviving_provider,
        description=description,
    )
    if cleanup.attempt():
        return True
    retire_resource(cleanup.attempt)
    return False
