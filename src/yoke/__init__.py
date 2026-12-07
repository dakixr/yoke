from __future__ import annotations

from typing import TYPE_CHECKING

from yoke._version import __version__

if TYPE_CHECKING:
    from yoke.agent import (
        AfterToolCallContext,
        AfterToolCallResult,
        AgentContext,
        AgentResult,
        BeforeToolCallContext,
        BeforeToolCallResult,
        CompactionPolicy,
        ContextManager,
        RuntimeAgent,
    )
    from yoke.agent.skills import load_skill_registry

_AGENT_EXPORTS = frozenset(
    {
        "AfterToolCallContext",
        "AfterToolCallResult",
        "RuntimeAgent",
        "AgentContext",
        "AgentResult",
        "BeforeToolCallContext",
        "BeforeToolCallResult",
        "CompactionPolicy",
        "ContextManager",
    }
)


def __getattr__(name: str) -> object:
    """Load public SDK exports only when callers request them."""
    if name in _AGENT_EXPORTS:
        from yoke import agent

        value = getattr(agent, name)
        globals()[name] = value
        return value
    if name == "load_skill_registry":
        from yoke.agent.skills import load_skill_registry

        globals()[name] = load_skill_registry
        return load_skill_registry
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "AfterToolCallContext",
    "AfterToolCallResult",
    "AgentContext",
    "AgentResult",
    "BeforeToolCallContext",
    "BeforeToolCallResult",
    "CompactionPolicy",
    "ContextManager",
    "RuntimeAgent",
    "__version__",
    "load_skill_registry",
]
