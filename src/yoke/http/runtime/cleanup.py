"""Single-flight cleanup of an owned agent followed by its provider."""

from __future__ import annotations

import logging
from concurrent.futures import Future
from dataclasses import dataclass
from typing import TYPE_CHECKING

from yoke.agent.loop.agent import RuntimeAgent
from yoke.ai.providers.base import Provider

if TYPE_CHECKING:
    from yoke.http.runtime.resources import SessionRuntimeResources

LOGGER = logging.getLogger(__name__)


def close_agent_object(agent: CleanupTarget, *, label: str, log_failure: bool) -> bool:
    """Close an agent once; return whether ownership may advance to its provider."""
    try:
        agent.close()
        return True
    except Exception:
        if log_failure:
            LOGGER.exception("Failed to close %s.", label)
        return agent.closed


def close_provider_object(provider: Provider, *, label: str, log_failure: bool) -> bool:
    """Close a provider once; return whether closure succeeded."""
    try:
        provider.close()
        return True
    except Exception:
        if log_failure:
            LOGGER.exception("Failed to close provider for %s.", label)
        return False


@dataclass(slots=True)
class RetiredProvider:
    """A provider-only owner using the same single-flight cleanup as agents."""

    provider: Provider

    @property
    def closed(self) -> bool:
        """A provider-only owner has no agent state to close."""
        return True

    def close(self) -> None:
        """Advance straight to closing the provider."""


type CleanupTarget = RuntimeAgent | RetiredProvider


class AgentCleanup:
    """Mutable state for one single-flight agent and provider cleanup."""

    def __init__(self, owner: SessionRuntimeResources, agent: CleanupTarget) -> None:
        self.owner = owner
        self.agent = agent
        self.agent_terminal = False
        self.provider: Provider | None = None
        self.failures = 0
        self.completion: Future[None] | None = None

    def attempt(self) -> bool:
        """Attempt agent and provider cleanup on the owned retirement thread."""
        label = f"HTTP agent for session {self.owner.session_id}"
        if not self.agent_terminal:
            self.agent_terminal = close_agent_object(
                self.agent, label=label, log_failure=self.failures == 0
            )
            if not self.agent_terminal:
                self.failures += 1
                return False
        if self.provider is None:
            self.provider = self.owner.remove_terminal_agent(self.agent)
        if self.provider is not None:
            if not close_provider_object(
                self.provider, label=label, log_failure=self.failures == 0
            ):
                self.failures += 1
                return False
            self.owner.remove_terminal_provider(self.provider)
            self.provider = None
        self.owner.finish_cleanup(self)
        return True
