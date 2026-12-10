"""ACP turn ownership and native lifecycle notification projection."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, cast
from urllib.parse import quote

from acp import RequestError
from acp import schema as s

from yoke._json import is_mapping
from yoke.acp.prompting import decode_prompt
from yoke.acp.state import ActiveTurn
from yoke.acp.tools import ToolCallProjector
from yoke.acp.usage import TurnUsage

if TYPE_CHECKING:
    from yoke.acp.bridge import YokeAcpAgent

_PROCESS_TOOLS = ("command_exec", "python_exec", "process_read", "process_input")


async def _reconcile_tool(
    agent: YokeAcpAgent,
    session_id: str,
    data: Mapping[str, object],
    tools: ToolCallProjector,
) -> None:
    call_id = str(data["id"])
    if tools.has_completed(call_id):
        return
    if not tools.has_started(call_id):
        await _emit_tool(
            agent,
            session_id,
            "session.tool.started",
            {
                "tool_call_id": call_id,
                "tool_name": data["name"],
                "tool_arguments": data["arguments"],
            },
            tools,
        )
    # Live tool events are ephemeral. The settled transcript supplies exact
    # call ownership, and the inspector supplies the actual raw result.
    try:
        info = await agent.native.data(
            "GET",
            agent.native.path(session_id, "/tool-call/" + quote(call_id, safe="")),
        )
    except Exception:  # noqa: BLE001 - raw result enrichment is optional; live projection continues without it
        return
    if not is_mapping(info) or info.get("id") != call_id:
        return
    if info.get("status") not in ("ok", "failed", "cancelled"):
        return
    args = info.get("arguments")
    executed = args.get("executed") if isinstance(args, Mapping) else None
    await _emit_tool(
        agent,
        session_id,
        "session.tool.ended",
        {
            "tool_call_id": call_id,
            "tool_name": info["toolName"],
            "executed_arguments": executed,
            "result": info.get("result"),
            "ok": info["status"] == "ok",
        },
        tools,
    )


async def _track_processes(
    agent: YokeAcpAgent, session_id: str, data: Mapping[str, object]
) -> None:
    tool_name = data.get("tool_name")
    result = data.get("result")
    if tool_name not in _PROCESS_TOOLS or not isinstance(result, Mapping):
        return
    raw_items = result.get("items", []) if tool_name == "process_read" else [result]
    if not isinstance(raw_items, list):
        return
    call_id = str(data["tool_call_id"])
    for process in raw_items:
        if not isinstance(process, Mapping) or process.get("running") is not True:
            continue
        runtime_id = process.get("session_id")
        if type(runtime_id) is int:
            await agent.native.process_monitor.track(
                session_id, runtime_id, call_id, agent.update
            )


async def _emit_tool(
    agent: YokeAcpAgent,
    session_id: str,
    kind: str,
    data: Mapping[str, object],
    tools: ToolCallProjector,
) -> None:
    call_id = str(data["tool_call_id"])
    started = kind == "session.tool.started"
    if tools.has_completed(call_id) or (started and tools.has_started(call_id)):
        return
    await agent.update(session_id, tools.update(start=started, data=data))
    if not started:
        await _track_processes(agent, session_id, data)


async def emit(
    agent: YokeAcpAgent,
    session_id: str,
    kind: str,
    data: Mapping[str, object],
    tools: ToolCallProjector,
) -> None:
    if kind == "session.tool.reconcile":
        await _reconcile_tool(agent, session_id, data, tools)
    elif kind == "answer" or (
        kind == "session.message.updated" and data.get("phase") == "commentary"
    ):
        # Commentary arrives before native entries are persisted. Scope its
        # boundary to this input and model iteration; settled answers carry the
        # saved entry ID used by session/load.
        message_id = (
            str(data["messageID"])
            if kind == "answer"
            else f"yoke:commentary:{data['inputID']}:{data.get('iteration', uuid.uuid4().hex)}"
        )
        await agent.update(
            session_id,
            {
                "sessionUpdate": "agent_message_chunk",
                "messageId": message_id,
                "content": {"type": "text", "text": data["content"]},
            },
        )
    elif kind in ("session.tool.started", "session.tool.ended"):
        await _emit_tool(agent, session_id, kind, data, tools)


def _extract_meta(kwargs: Mapping[str, object]) -> tuple[dict[str, object], str]:
    raw_meta = kwargs.get("_meta") or {}
    if not is_mapping(raw_meta):
        raise RequestError(-32602, "Invalid prompt metadata")
    # ACP's router unpacks request _meta into keyword arguments. Also accept
    # the explicit mapping used by direct callers, without relaxing the marker.
    meta: dict[str, object] = {
        "yokeContinuation": kwargs.get("yokeContinuation", False),
        **raw_meta,
    }
    input_id = meta.get("yokeInputID", kwargs.get("yokeInputID", str(uuid.uuid4())))
    if not isinstance(input_id, str) or not input_id.strip():
        raise RequestError(-32602, "yokeInputID must be a nonempty string")
    return meta, input_id


async def prompt(
    agent: YokeAcpAgent,
    session_id: str,
    blocks: Sequence[object],
    kwargs: Mapping[str, object],
) -> s.PromptResponse:
    agent.known(session_id)
    meta, input_id = _extract_meta(kwargs)
    decoded = decode_prompt(
        blocks,
        meta,
        images=agent.catalogs[session_id][agent.sessions[session_id].model]["images"]
        is True,
    )
    async with agent.exclusive(session_id):
        work = ActiveTurn(
            cancel=False,
            wake=asyncio.Event(),
            done=asyncio.Event(),
            task=asyncio.current_task(),
        )
        agent.active[session_id] = work
        tools = ToolCallProjector()
        usage = TurnUsage()
        reason = "failed"
        try:
            session = await agent.native.data("GET", agent.native.path(session_id))
            location = session.get("location") if isinstance(session, Mapping) else None
            cwd = location.get("directory") if isinstance(location, Mapping) else None
            tools.cwd = cwd if isinstance(cwd, str) else None

            async def observe(event: str, data: Mapping[str, object]) -> None:
                if event == "session.model.ended":
                    usage.add_model_end(data)
                await emit(agent, session_id, event, data, tools)

            reason = await agent.native.turn(
                session_id, decoded, input_id, work, observe
            )
            return s.PromptResponse(
                stop_reason=cast(s.StopReason, reason), usage=usage.acp()
            )
        finally:
            await _finish_tools(agent, session_id, tools, work, reason)


async def _finish_tools(
    agent: YokeAcpAgent,
    session_id: str,
    tools: ToolCallProjector,
    work: ActiveTurn,
    reason: str,
) -> None:
    try:
        interrupted = reason == "cancelled" or (reason != "end_turn" and work.cancel)
        for update in tools.finish(interrupted=interrupted):
            try:
                await agent.update(session_id, update)
            except Exception:  # noqa: BLE001 - a failed client update stops tool replay, but turn bookkeeping must settle
                break
    finally:
        work.done.set()
        agent.active.pop(session_id, None)
