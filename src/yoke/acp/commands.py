"""Executable ACP commands advertised alongside workspace skills."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING
from urllib.parse import quote

from acp import schema as s
from pydantic import BaseModel

if TYPE_CHECKING:
    from yoke.acp.bridge import YokeAcpAgent

type _CommandHandler = Callable[[YokeAcpAgent, str, str], Awaitable[object]]

COMMANDS: dict[str, tuple[str, str | None]] = {
    "compact": ("Compact older conversation context", None),
    "info": ("Show session metadata", None),
    "title": ("Set the session title", "New title"),
    "model": (
        "Select a provider:model and optional reasoning effort",
        "provider:model [effort]",
    ),
    "skill": ("Activate a workspace skill", "Skill name"),
    "ps": ("Show managed processes", None),
    "agents": ("Show Yoke SDK agents", None),
    "mcp": ("Show connected MCP servers", None),
    "shortcuts": ("Show ACP commands", None),
}


def available_commands(
    skills: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    builtin: list[dict[str, object]] = [
        {
            "name": name,
            "description": description,
            **({"input": {"hint": hint}} if hint else {}),
        }
        for name, (description, hint) in COMMANDS.items()
    ]
    skill_cmds: list[dict[str, object]] = [
        {"name": f"${skill['name']}", "description": skill["description"]}
        for skill in skills
    ]
    return builtin + skill_cmds


async def _cmd_compact(agent: YokeAcpAgent, session_id: str, _arg: str) -> str:
    native = agent.native
    await native.data(
        "POST", native.path(session_id, "/compact"), json={"reason": "manual"}
    )
    status = await native.record(
        "POST", native.path(session_id, "/wait?timeoutMs=30000")
    )
    if status["state"] == "error":
        return "Compaction failed: " + str(status.get("error"))
    if status["state"] != "idle":
        return "Compaction is still running."
    return "Compaction finished. Older context was summarized if needed."


async def _cmd_title(agent: YokeAcpAgent, session_id: str, argument: str) -> object:
    return await agent.native.data(
        "PATCH", agent.native.path(session_id), json={"title": argument}
    )


async def _cmd_model(agent: YokeAcpAgent, session_id: str, argument: str) -> object:
    selection = argument.split()
    if selection:
        await agent.set_config_option_unlocked("model", session_id, selection[0])
        if len(selection) > 1:
            await agent.set_config_option_unlocked(
                "reasoningEffort", session_id, selection[1]
            )
    return agent.options(session_id)


async def _cmd_skill(agent: YokeAcpAgent, session_id: str, argument: str) -> object:
    return await agent.native.data(
        "POST",
        agent.native.path(
            session_id, "/skill/" + quote(argument, safe="") + "/activate"
        ),
        json={},
    )


async def _cmd_shortcuts(_agent: YokeAcpAgent, _session_id: str, _arg: str) -> str:
    return "\n".join(f"/{name} - {desc}" for name, (desc, _) in COMMANDS.items())


async def _cmd_info(agent: YokeAcpAgent, session_id: str, _arg: str) -> object:
    return await agent.native.data("GET", agent.native.path(session_id))


async def _cmd_mcp(agent: YokeAcpAgent, session_id: str, _arg: str) -> object:
    return await agent.native.data("GET", agent.native.path(session_id, "/mcp"))


async def _cmd_ps(agent: YokeAcpAgent, session_id: str, _arg: str) -> object:
    return await agent.native.data("GET", "process", params={"sessionID": session_id})


async def _cmd_agents(agent: YokeAcpAgent, session_id: str, _arg: str) -> object:
    return await agent.native.data("GET", "agent-run", params={"sessionID": session_id})


_HANDLERS: dict[str, _CommandHandler] = {
    "compact": _cmd_compact,
    "title": _cmd_title,
    "model": _cmd_model,
    "skill": _cmd_skill,
    "shortcuts": _cmd_shortcuts,
    "info": _cmd_info,
    "mcp": _cmd_mcp,
    "ps": _cmd_ps,
    "agents": _cmd_agents,
}


def _parse_command(blocks: Sequence[object]) -> tuple[_CommandHandler, str] | None:
    if len(blocks) != 1:
        return None
    first = blocks[0]
    block = first.model_dump() if isinstance(first, BaseModel) else first
    if not isinstance(block, Mapping) or block.get("type") != "text":
        return None
    raw_text = block.get("text")
    if not isinstance(raw_text, str):
        return None
    command, _, argument = raw_text.strip().partition(" ")
    if not command.startswith("/"):
        return None
    handler = _HANDLERS.get(command[1:])
    return (handler, argument) if handler is not None else None


async def run_command(
    agent: YokeAcpAgent, session_id: str, blocks: Sequence[object]
) -> s.PromptResponse | None:
    parsed = _parse_command(blocks)
    if parsed is None:
        return None
    handler, argument = parsed
    async with agent.exclusive(session_id):
        result = await handler(agent, session_id, argument)
        text = result if isinstance(result, str) else json.dumps(result, indent=2)
        await agent.update(
            session_id,
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            },
        )
        await agent.notifications.refresh(session_id)
    return s.PromptResponse(stop_reason="end_turn")
