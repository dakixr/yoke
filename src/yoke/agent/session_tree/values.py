"""Public immutable values for session trees."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, override

from yoke.agent.models import (
    ConversationEntry,
    Message,
    MessagePhase,
    Role,
    TokenUsage,
    ToolCall,
)

if TYPE_CHECKING:
    from collections.abc import Iterator


class EntryRef:
    """An opaque, session-scoped reference to one tree entry."""

    __slots__ = ("__entry_id", "__scope")

    def __init__(self, scope: str, entry_id: str) -> None:
        self.__scope = scope
        self.__entry_id = entry_id

    @property
    def display(self) -> str:
        """Return a short token suitable for user interfaces and logs."""
        return self.__entry_id[:8]

    @override
    def __repr__(self) -> str:
        """Return a safe representation without the persistence identifier."""
        return f"EntryRef({self.display!r})"

    @override
    def __hash__(self) -> int:
        """Hash the opaque session-scoped identity."""
        return hash((self.__scope, self.__entry_id))

    @override
    def __eq__(self, other: object) -> bool:
        """Compare opaque session-scoped identity."""
        if not isinstance(other, EntryRef):
            return NotImplemented
        return (self.__scope, self.__entry_id) == (
            other.__scope,
            other.__entry_id,
        )

    def entry_id_in(self, scope: str) -> str | None:
        """Return the entry identifier when this reference belongs to ``scope``."""
        return self.__entry_id if self.__scope == scope else None


@dataclass(frozen=True, slots=True)
class MessageView:
    """An immutable message view that returns defensive copies for mutable fields."""

    _message: Message

    @classmethod
    def of(cls, message: Message) -> MessageView:
        """Return a view over a private copy of ``message``."""
        return cls(message.model_copy(deep=True))

    def to_message(self) -> Message:
        """Return a new mutable message model."""
        return self._message.model_copy(deep=True)

    @property
    def role(self) -> Role:
        """Return the message role."""
        return self._message.role

    @property
    def content(self) -> object:
        """Return a defensive copy of the message content."""
        return self._message.model_copy(deep=True).content

    @property
    def tool_call_id(self) -> str | None:
        """Return the associated tool call identifier, if present."""
        return self._message.tool_call_id

    @property
    def tool_calls(self) -> tuple[ToolCall, ...]:
        """Return defensive copies of tool calls."""
        return tuple(call.model_copy(deep=True) for call in self._message.tool_calls)

    @property
    def phase(self) -> MessagePhase | None:
        """Return the assistant message phase."""
        return self._message.phase

    @property
    def reasoning_content(self) -> str | None:
        """Return provider reasoning content, if present."""
        return self._message.reasoning_content

    @property
    def usage(self) -> TokenUsage | None:
        """Return a defensive token-usage copy."""
        return (
            self._message.usage.model_copy(deep=True)
            if self._message.usage is not None
            else None
        )

    def text_content(self) -> str | None:
        """Return readable text from the message."""
        return self._message.text_content()


@dataclass(frozen=True, slots=True)
class TreeExport:
    """A persistence-compatible defensive snapshot."""

    entries: tuple[ConversationEntry, ...]
    leaf_id: str | None

    def __iter__(self) -> Iterator[object]:
        """Support direct unpacking into entries and current leaf."""
        yield self.entries
        yield self.leaf_id

    def to_json(self) -> str:
        """Return a portable JSON representation of the snapshot."""
        return json.dumps(
            {
                "entries": [entry.model_dump(mode="json") for entry in self.entries],
                "leaf_id": self.leaf_id,
            },
            separators=(",", ":"),
        )
