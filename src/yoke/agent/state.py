"""Storage-agnostic agent state capture and hydration primitives."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Protocol

from pydantic import BaseModel

from yoke.agent.models import ConversationEntry, Message
from yoke.agent.session_tree import ConversationProjection, SessionTree
from yoke.agent.skills.models import ActiveSkill, SkillSpec

if TYPE_CHECKING:
    from yoke.agent.loop.agent import RuntimeAgent
    from yoke.agent.skills.registry import SkillRegistry


class ConversationSource(Protocol):
    """An agent whose structured conversation can be captured."""

    @property
    def conversation_entries(self) -> Sequence[ConversationEntry]: ...


class AgentState(BaseModel):
    """Portable structured state captured from an agent."""

    conversation_entries: list[ConversationEntry] | None = None
    active_skills: list[ActiveSkill] | None = None
    skill_dirs: list[str] | None = None

    @property
    def messages(self) -> list[Message]:
        """Transcript projection derived from structured conversation state."""
        return transcript_messages_from_entries(self.conversation_entries)


def capture_agent_state(
    agent: ConversationSource,
    *,
    messages: Sequence[Message] | None = None,
    conversation_entries: Sequence[ConversationEntry] | None = None,
) -> AgentState:
    """Capture structured state from an agent.

    Explicit conversation entries take precedence over explicit transcript
    messages, which take precedence over the agent's own entries. Entries
    preserve memory snapshots and compaction handoffs. Skill state is captured
    from runtime agents only.
    """
    from yoke.agent.loop.agent import RuntimeAgent

    if conversation_entries is not None:
        resolved_entries = _copy_conversation_entries(conversation_entries)
    elif messages is not None:
        resolved_entries = conversation_entries_from_messages(messages)
    else:
        resolved_entries = _copy_conversation_entries(agent.conversation_entries)
    if not isinstance(agent, RuntimeAgent):
        return AgentState(conversation_entries=resolved_entries)
    return AgentState(
        conversation_entries=resolved_entries,
        active_skills=[skill.model_copy(deep=True) for skill in agent.active_skills],
        skill_dirs=_skill_dirs(agent.skill_registry),
    )


def hydrate_agent_state(
    agent: RuntimeAgent,
    state: AgentState,
    *,
    available_skills: Sequence[SkillSpec] | None = None,
) -> None:
    """Hydrate a runtime agent from structured state."""
    agent.load_conversation(
        conversation_entries=state.conversation_entries,
        available_skills=available_skills,
        active_skills=state.active_skills,
    )


def transcript_messages_from_entries(
    entries: Sequence[ConversationEntry] | None,
    *,
    leaf_id: str | None = None,
) -> list[Message]:
    """Return transcript messages from canonical conversation entries."""
    if entries is None:
        return []
    projection = SessionTree.restore(entries, leaf_id=leaf_id).project(
        ConversationProjection()
    )
    return [message.model_copy(deep=True) for message in projection.transcript_messages]


def conversation_entries_from_messages(
    messages: Sequence[Message] | None,
) -> list[ConversationEntry]:
    """Build canonical conversation entries from legacy message history."""
    valid_messages = [
        message for message in messages or [] if isinstance(message, Message)
    ]
    return list(SessionTree.from_messages(valid_messages).entries)


def active_branch_entries(
    entries: Sequence[ConversationEntry] | None,
    *,
    leaf_id: str | None = None,
) -> list[ConversationEntry] | None:
    """Return entries on the active branch from root to leaf."""
    if entries is None:
        return None
    projection = SessionTree.restore(entries, leaf_id=leaf_id).project(
        ConversationProjection()
    )
    return [entry.model_copy(deep=True) for entry in projection.runtime_entries]


def _skill_dirs(registry: SkillRegistry | None) -> list[str] | None:
    if registry is None:
        return None
    return sorted({str(skill.root.parent) for skill in registry.skills})


def _copy_conversation_entries(
    entries: Sequence[ConversationEntry],
) -> list[ConversationEntry]:
    return [entry.model_copy(deep=True) for entry in entries]
