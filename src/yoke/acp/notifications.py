"""Standard ACP session metadata and interactive requests over native events."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, assert_never

from acp import schema as s

from yoke._json import is_json_list, is_mapping
from yoke.acp.native import fail, object_field
from yoke.acp.observation.hub import (
    HubEvent,
    ReconcileTick,
    StreamConnected,
    StreamDisconnected,
    StreamEvent,
)

if TYPE_CHECKING:
    from yoke.acp.bridge import YokeAcpAgent

LOGGER = logging.getLogger(__name__)
_COMPACTION_STARTED = frozenset(
    {"session.compaction.started", "session.compaction.summary.started"}
)
_COMPACTION_APPLIED = frozenset(
    {"session.compaction.ended", "session.context.compacted"}
)
_PERMISSION_OPTIONS = [
    s.PermissionOption(option_id="allow", name="Allow once", kind="allow_once"),
    s.PermissionOption(option_id="deny", name="Deny", kind="reject_once"),
]


def _elicitation_mode(
    session_id: str, question: str, options: list[str], *, multiple: bool
) -> s.ElicitationFormSessionMode:
    if multiple:
        items: s.StringMultiSelectItems | s.OtherMultiSelectItems = (
            s.StringMultiSelectItems(type="string", enum=options)
            if options
            else s.OtherMultiSelectItems(type="string")
        )
        prop: (
            s.ElicitationStringPropertySchema | s.ElicitationMultiSelectPropertySchema
        ) = s.ElicitationMultiSelectPropertySchema(
            type="array", title=question, items=items, min_items=1
        )
    else:
        prop = s.ElicitationStringPropertySchema(
            type="string", title=question, enum=options or None
        )
    return s.ElicitationFormSessionMode(
        session_id=session_id,
        requested_schema=s.ElicitationSchema(
            type="object", properties={"answer": prop}, required=["answer"]
        ),
    )


class SessionNotifications:
    def __init__(self, agent: YokeAcpAgent) -> None:
        self.agent = agent
        self.sessions: set[str] = set()
        self.sent: dict[tuple[str, str], dict[str, object]] = {}
        self.requests: dict[tuple[str, str], asyncio.Task[None]] = {}
        self.compactions: dict[str, str] = {}
        self._compaction_serial = 0
        self.roots: dict[str, str] = {}
        self._hub_subscription = False

    async def attach(self, session_id: str) -> None:
        self.sessions.add(session_id)
        await self.refresh(session_id, commands=True)
        if not self._hub_subscription:
            await self.agent.native.event_hub.subscribe(self._on_event)
            self._hub_subscription = True
            await self.agent.native.event_hub.ready.wait()

    async def detach(self, session_id: str) -> None:
        self.sessions.discard(session_id)
        self.roots.pop(session_id, None)
        self.sent = {
            key: value for key, value in self.sent.items() if key[0] != session_id
        }
        for key, task in list(self.requests.items()):
            if key[0] == session_id:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def close(self) -> None:
        if self._hub_subscription:
            await self.agent.native.event_hub.unsubscribe(self._on_event)
            self._hub_subscription = False
        for session_id in list(self.sessions):
            await self.detach(session_id)

    async def publish(self, session_id: str, update: dict[str, object]) -> None:
        key = (session_id, str(update["sessionUpdate"]))
        if self.sent.get(key) != update:
            await self.agent.update(session_id, update)
            self.sent[key] = update

    async def refresh(self, session_id: str, *, commands: bool = False) -> None:
        data = await self.agent.native.record("GET", self.agent.native.path(session_id))
        directory = str(object_field(data, "location")["directory"])
        self.roots[session_id] = directory
        time_info = data.get("time")
        updated_at = (
            time_info.get("updated") if isinstance(time_info, Mapping) else None
        )
        await self.publish(
            session_id,
            {
                "sessionUpdate": "session_info_update",
                "title": data.get("title"),
                "updatedAt": updated_at,
            },
        )
        context_usage = data.get("contextUsage")
        await self.usage(session_id, context_usage if is_mapping(context_usage) else {})
        await self._refresh_selection(session_id, data)
        await self._refresh_client_state(session_id)
        if commands:
            from yoke.acp.commands import available_commands

            skills = await self.agent.native.skills(directory)
            await self.publish(
                session_id,
                {
                    "sessionUpdate": "available_commands_update",
                    "availableCommands": available_commands(skills),
                },
            )

    async def _refresh_selection(
        self, session_id: str, data: Mapping[str, object]
    ) -> None:
        if session_id not in self.agent.sessions:
            return
        before = self.agent.options(session_id)
        self.agent.remember(
            session_id,
            data,
            self.agent.catalogs[session_id],
            self.agent.default_model or self.agent.sessions[session_id].model,
        )
        after = self.agent.options(session_id)
        if before != after:
            await self.publish(
                session_id,
                {"sessionUpdate": "config_option_update", "configOptions": after},
            )

    async def _refresh_client_state(self, session_id: str) -> None:
        client = await self.agent.native.data(
            "GET", self.agent.native.path(session_id, "/client")
        )
        plan = client.get("plan") if is_mapping(client) else None
        if is_mapping(plan):
            await self.event(session_id, "session.plan.updated", plan)
        pending: set[tuple[str, str]] = set()
        for resource in ("permission", "question"):
            items = await self.agent.native.data(
                "GET", self.agent.native.path(session_id, "/" + resource)
            )
            if not is_json_list(items):
                raise fail(f"Native {resource} list is invalid")
            for item in items:
                if not is_mapping(item):
                    raise fail(f"Native {resource} list is invalid")
                pending.add((session_id, str(item["id"])))
                await self.event(session_id, f"session.{resource}.requested", item)
        for key, task in list(self.requests.items()):
            if key[0] == session_id and key not in pending:
                task.cancel()

    async def usage(self, session_id: str, data: Mapping[str, object]) -> None:
        used = data.get("input_tokens", data.get("estimated_input_tokens"))
        size = data.get("max_total_tokens")
        if type(used) is int and type(size) is int and used >= 0 and size > 0:
            await self.publish(
                session_id,
                {"sessionUpdate": "usage_update", "used": used, "size": size},
            )

    async def event(
        self, session_id: str, kind: str, data: Mapping[str, object]
    ) -> None:
        if kind == "session.context.updated":
            await self.usage(session_id, data)
        elif kind in {"session.updated", "session.selection.changed"}:
            await self.refresh(session_id)
        elif kind == "session.plan.updated":
            steps = data.get("steps")
            entries = (
                [
                    {
                        "content": step["step"],
                        "status": step["status"],
                        "priority": "medium",
                    }
                    for step in steps
                    if is_mapping(step)
                ]
                if isinstance(steps, list)
                else []
            )
            await self.publish(
                session_id, {"sessionUpdate": "plan", "entries": entries}
            )
        elif (
            kind.startswith("session.compaction.")
            or kind == "session.context.compacted"
        ):
            await self._emit_compaction(session_id, kind, data)
        elif kind in {"session.permission.requested", "session.question.requested"}:
            self._schedule_interaction(session_id, kind, data)

    async def _emit_compaction(
        self, session_id: str, kind: str, data: Mapping[str, object]
    ) -> None:
        """Project one compaction as one tool call.

        A manual compaction is keyed by its operation. An automatic one starts
        when its summary starts and completes only when the checkpoint is
        applied (``session.context.compacted``): a finished summary call does
        not mean the history was replaced. Several automatic compactions in one
        input each get their own call.
        """
        started = kind in _COMPACTION_STARTED
        if started:
            operation = data.get("operationID")
            if operation is None:
                self._compaction_serial += 1
                operation = (
                    f"{data.get('inputID', 'automatic')}:{self._compaction_serial}"
                )
            self.compactions[session_id] = f"yoke-compaction:{operation}"
        call_id = self.compactions.get(session_id)
        if call_id is None:
            return  # A terminal event for a compaction this client never saw.
        summary_failed = kind == "session.compaction.summary.ended" and (
            data.get("ok") is False
        )
        failed = kind == "session.compaction.failed" or summary_failed
        ended = failed or kind in _COMPACTION_APPLIED
        status = "failed" if failed else "completed" if ended else "in_progress"
        await self.agent.update(
            session_id,
            {
                "sessionUpdate": "tool_call" if started else "tool_call_update",
                "toolCallId": call_id,
                "title": "Compact conversation",
                "kind": "think",
                "status": status,
                "rawOutput": dict(data),
            },
        )
        if ended:
            self.compactions.pop(session_id, None)

    def _schedule_interaction(
        self, session_id: str, kind: str, data: Mapping[str, object]
    ) -> None:
        key = (session_id, str(data["id"]))
        if key not in self.requests:
            task = asyncio.create_task(self.interact(session_id, kind, data))
            self.requests[key] = task
            task.add_done_callback(lambda _done: self.requests.pop(key, None))

    async def interact(
        self, session_id: str, kind: str, data: Mapping[str, object]
    ) -> None:
        permission = kind == "session.permission.requested"
        path = self.agent.native.path(
            session_id,
            ("/permission/" if permission else "/question/") + str(data["id"]),
        )
        accepted = False
        answers: list[str] = []
        try:
            if permission:
                accepted = await self._request_permission(session_id, data)
            else:
                accepted, answers = await self._request_question(session_id, data)
        except Exception:  # noqa: BLE001 - client failure must still post a reply so the native request settles
            LOGGER.warning("ACP client could not answer an interactive request")
        finally:
            await self._reply_interaction(
                path, permission=permission, accepted=accepted, answers=answers
            )

    async def _request_permission(
        self, session_id: str, data: Mapping[str, object]
    ) -> bool:
        from yoke.acp.tools import ToolCallProjector

        conn = self.agent.conn
        if conn is None:
            return False
        call = data.get("toolCall")
        tool_call: dict[str, object]
        if is_mapping(call) and isinstance(call.get("rawInput"), dict):
            projected = ToolCallProjector(self.roots.get(session_id)).update(
                start=True,
                data={
                    "tool_call_id": call["toolCallId"],
                    "tool_name": call["title"],
                    "tool_arguments": call["rawInput"],
                },
            )
            projected.pop("sessionUpdate", None)
            tool_call = projected
        elif is_mapping(call):
            tool_call = dict(call)
        else:
            tool_call = {"toolCallId": data["id"], "title": data["message"]}
        response = await conn.request_permission(
            session_id=session_id, tool_call=tool_call, options=_PERMISSION_OPTIONS
        )
        outcome = response.outcome
        return outcome.outcome == "selected" and outcome.option_id == "allow"

    async def _request_question(
        self, session_id: str, data: Mapping[str, object]
    ) -> tuple[bool, list[str]]:
        conn = self.agent.conn
        if conn is None:
            return False, []
        question = str(data["question"])
        raw_options = data.get("options")
        options = (
            [item for item in raw_options if isinstance(item, str)]
            if isinstance(raw_options, list)
            else []
        )
        mode = _elicitation_mode(
            session_id, question, options, multiple=bool(data.get("multiple"))
        )
        response = await conn.create_elicitation(message=question, mode=mode)
        if response.action != "accept" or not isinstance(response.content, Mapping):
            return False, []
        answer = response.content.get("answer")
        if isinstance(answer, str):
            return True, [answer]
        if isinstance(answer, list):
            items = [item for item in answer if isinstance(item, str)]
            return bool(items), items
        return False, []

    async def _reply_interaction(
        self,
        path: str,
        *,
        permission: bool,
        accepted: bool,
        answers: list[str],
    ) -> None:
        native = self.agent.native
        try:
            if permission:
                await native.data(
                    "POST",
                    path + "/reply",
                    json={"reply": "allow" if accepted else "deny"},
                )
            elif accepted:
                await native.data("POST", path + "/reply", json={"answers": answers})
            else:
                await native.data("POST", path + "/reject")
        except Exception:  # noqa: BLE001 - the reply races native resolution; settled requests are expected
            LOGGER.debug("Interactive request already resolved")

    async def _on_event(self, event: HubEvent) -> None:
        match event:
            case ReconcileTick() | StreamConnected(reconnected=True):
                for session_id in list(self.sessions):
                    await self.refresh(session_id)
            case StreamConnected() | StreamDisconnected():
                return
            case StreamEvent(type="catalog.updated"):
                for attached in list(self.sessions):
                    await self.refresh(attached, commands=True)
            case StreamEvent(type=kind, session_id=session_id, data=data):
                if session_id is not None and session_id in self.sessions:
                    await self.event(session_id, kind, data)
            case _:
                assert_never(event)
