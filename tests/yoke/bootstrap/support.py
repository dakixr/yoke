from __future__ import annotations

from typing import Any, cast

from yoke.agent.models import Message
from yoke.ai.providers.base import ProviderDefaults


class StaticProvider(ProviderDefaults):
    def __init__(self, message: Message) -> None:
        self.message = message
        self.calls: list[list[Message]] = []

    def complete(
        self, messages: list[Message], tools: list[dict[str, object]]
    ) -> Message:
        self.calls.append(messages)
        return self.message


def execute_tool(
    tools: list[Any], name: str, arguments: dict[str, object]
) -> dict[str, object]:
    for tool in tools:
        if tool.name == name:
            return cast(dict[str, object], tool.parse_arguments(arguments).execute())
    return {"ok": False, "error": f"Unknown tool: {name}"}
