"""ACP session lifecycle and ephemeral client activation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from acp import RequestError
from acp import schema as s
from pydantic import BaseModel

from yoke._json import is_mapping
from yoke.acp import model_state as ms
from yoke.acp.native import fail, object_field
from yoke.acp.prompting import replay_history

if TYPE_CHECKING:
    from yoke.acp.bridge import AcpMcpServer, YokeAcpAgent

MODES = {
    "full-access": "Full access",
    "approval-required": "Ask before changes",
    "auto-accept-edits": "Accept file edits",
    "plan": "Plan",
}

type _SessionState = tuple[
    list[s.SessionConfigOptionSelect | s.SessionConfigOptionBoolean],
    ms.ModelState,
    s.SessionModeState,
]


def _pairs(raw: object) -> dict[str, object]:
    if not isinstance(raw, list):
        return {}
    return {
        str(item["name"]): item["value"]
        for item in raw
        if is_mapping(item) and "name" in item and "value" in item
    }


def _convert_server(server: AcpMcpServer | Mapping[str, object]) -> dict[str, object]:
    data: Mapping[str, object] = (
        server.model_dump(by_alias=True, exclude_none=True)
        if isinstance(server, BaseModel)
        else server
    )
    kind = data.get("type", "stdio")
    if kind not in {"stdio", "http"}:
        raise RequestError(-32602, "Supported client MCP transports are stdio and HTTP")
    if kind == "stdio":
        return {
            "name": str(data["name"]),
            "transport": "stdio",
            "command": data["command"],
            "args": data.get("args", []),
            "env": _pairs(data.get("env")),
        }
    return {
        "name": str(data["name"]),
        "transport": "streamable-http",
        "url": data["url"],
        "headers": _pairs(data.get("headers")),
    }


class SessionLifecycle:
    def __init__(self, agent: YokeAcpAgent) -> None:
        self.agent = agent
        self.owner = uuid4().hex
        self.configs: dict[str, dict[str, object]] = {}

    @staticmethod
    def scope(cwd: str, additional_directories: list[str] | None) -> str:
        if not Path(cwd).is_absolute():
            raise RequestError(-32602, "cwd must be absolute")
        if any(not Path(item).is_absolute() for item in additional_directories or []):
            raise RequestError(-32602, "Additional directories must be absolute")
        return str(Path(cwd).resolve())

    @staticmethod
    def servers(
        mcp_servers: Sequence[AcpMcpServer | Mapping[str, object]] | None,
    ) -> list[dict[str, object]]:
        servers = [_convert_server(server) for server in mcp_servers or ()]
        if len({server["name"] for server in servers}) != len(servers):
            raise RequestError(-32602, "MCP server names must be unique")
        return servers

    def client_config(
        self,
        session_id: str | None,
        mcp_servers: Sequence[AcpMcpServer | Mapping[str, object]] | None,
        additional_directories: list[str] | None,
    ) -> dict[str, object]:
        mode = self.configs.get(session_id or "", {}).get("mode", "approval-required")
        return {
            "owner": self.owner,
            "kind": "acp",
            "mode": mode,
            "mcpServers": self.servers(mcp_servers),
            "additionalDirectories": additional_directories or [],
        }

    async def configure(
        self,
        session_id: str,
        mcp_servers: Sequence[AcpMcpServer | Mapping[str, object]] | None,
        additional_directories: list[str] | None,
    ) -> None:
        config = self.client_config(session_id, mcp_servers, additional_directories)
        await self.agent.native.data(
            "PUT", self.agent.native.path(session_id, "/client"), json=config
        )
        self.configs[session_id] = config

    async def activate(self, session_id: str) -> None:
        agent = self.agent
        await agent.native.agent_monitor.attach(session_id, agent.update)
        if agent.conn is not None:
            await agent.notifications.attach(session_id)

    async def new(
        self,
        cwd: str,
        mcp_servers: Sequence[AcpMcpServer | Mapping[str, object]] | None,
        additional_directories: list[str] | None,
    ) -> ms.NewSessionResponse:
        agent = self.agent
        cwd = self.scope(cwd, additional_directories)
        config = self.client_config(None, mcp_servers, additional_directories)
        catalog, default = await agent.discover(cwd)
        provider, model = default.split(":", 1)
        body: dict[str, object] = {
            "origin": "acp",
            "location": {"directory": cwd},
            "selection": {
                "provider": provider,
                "model": model,
                "reasoningEffort": catalog[default]["defaultReasoningEffort"],
            },
            "client": config,
        }
        data = await agent.native.record("POST", "session", json=body)
        session_id = str(data["id"])
        self.configs[session_id] = config
        agent.remember(session_id, data, catalog, default)
        await self.activate(session_id)
        config_options, models, modes = self.state(session_id)
        return ms.NewSessionResponse(
            session_id=session_id,
            config_options=config_options,
            models=models,
            modes=modes,
        )

    async def restore(
        self,
        session_id: str,
        cwd: str,
        mcp_servers: Sequence[AcpMcpServer | Mapping[str, object]] | None,
        additional_directories: list[str] | None,
        *,
        replay: bool,
    ) -> _SessionState:
        agent = self.agent
        cwd = self.scope(cwd, additional_directories)
        async with agent.exclusive(session_id):
            data = await agent.native.record("GET", agent.native.path(session_id))
            directory = object_field(data, "location")["directory"]
            if not isinstance(directory, str):
                raise fail("Native session directory is invalid")
            if str(Path(directory).resolve()) != cwd:
                raise fail(
                    "cwd mismatch: native session belongs to a different directory"
                )
            catalog, default = await agent.discover(cwd)
            await agent.native.drained(session_id)
            await self.configure(session_id, mcp_servers, additional_directories)
            if data.get("archivedAt") is not None:
                await agent.native.data(
                    "PATCH", agent.native.path(session_id), json={"archived": False}
                )
            agent.remember(session_id, data, catalog, default)
            if replay:
                await replay_history(
                    session_id, await agent.native.messages(session_id), agent.update
                )
            await self.activate(session_id)
            return self.state(session_id)

    def state(self, session_id: str) -> _SessionState:
        agent = self.agent
        current_mode = str(self.configs.get(session_id, {}).get("mode", "full-access"))
        return (
            list(agent.config_options(session_id)),
            ms.model_state(agent.catalogs[session_id], agent.sessions[session_id]),
            s.SessionModeState(
                current_mode_id=current_mode,
                available_modes=[
                    s.SessionMode(id=key, name=value) for key, value in MODES.items()
                ],
            ),
        )

    async def mode(self, session_id: str, value: str | bool) -> None:
        if not isinstance(value, str) or value not in MODES:
            raise RequestError(-32602, "Unsupported session mode")
        config: dict[str, object] = {**self.configs[session_id], "mode": value}
        await self.agent.native.data(
            "PUT", self.agent.native.path(session_id, "/client"), json=config
        )
        self.configs[session_id] = config
        await self.agent.update(
            session_id, {"sessionUpdate": "current_mode_update", "currentModeId": value}
        )

    async def list_sessions(
        self, cwd: str | None, cursor: str | None
    ) -> s.ListSessionsResponse:
        params: dict[str, str | int | bool] = {"limit": 100, "archived": False}
        if cwd is not None:
            params["directory"] = self.scope(cwd, None)
        if cursor is not None:
            params["cursor"] = cursor
        result = await self.agent.native.request("GET", "session", params=params)
        raw_items = result["data"]
        sessions = (
            [_session_info(item) for item in raw_items if is_mapping(item)]
            if isinstance(raw_items, list)
            else []
        )
        raw_cursor = result.get("cursor")
        next_cursor = (
            raw_cursor.get("next") if isinstance(raw_cursor, Mapping) else None
        )
        return s.ListSessionsResponse(
            sessions=sessions,
            next_cursor=next_cursor if isinstance(next_cursor, str) else None,
        )

    async def fork(
        self,
        session_id: str,
        cwd: str,
        mcp_servers: Sequence[AcpMcpServer | Mapping[str, object]] | None,
        additional_directories: list[str] | None,
    ) -> ms.ForkSessionResponse:
        agent = self.agent
        cwd = self.scope(cwd, additional_directories)
        self.servers(mcp_servers)
        async with agent.exclusive(session_id):
            await agent.native.assert_idle(session_id)
            await agent.native.drained(session_id)
            data = await agent.native.record(
                "POST",
                agent.native.path(session_id, "/fork"),
                json={"location": {"directory": cwd}},
            )
        new_id = str(data["id"])
        catalog, default = await agent.discover(cwd)
        await self.configure(new_id, mcp_servers, additional_directories)
        agent.remember(new_id, data, catalog, default)
        await self.activate(new_id)
        config_options, models, modes = self.state(new_id)
        return ms.ForkSessionResponse(
            session_id=new_id,
            config_options=config_options,
            models=models,
            modes=modes,
        )

    async def close(self, session_id: str) -> None:
        agent = self.agent
        work = agent.active.get(session_id)
        if work is not None:
            work.cancel = True
            work.wake.set()
            await work.done.wait()
        async with agent.exclusive(session_id):
            try:
                await agent.notifications.detach(session_id)
                await agent.native.agent_monitor.detach(session_id)
                if session_id in self.configs:
                    await agent.native.data(
                        "DELETE",
                        agent.native.path(session_id, "/client"),
                        params={"owner": self.owner},
                    )
            finally:
                self.configs.pop(session_id, None)
                agent.sessions.pop(session_id, None)
                agent.catalogs.pop(session_id, None)


def _session_info(item: Mapping[str, object]) -> s.SessionInfo:
    location = item.get("location")
    directory = (
        str(location["directory"])
        if is_mapping(location) and "directory" in location
        else ""
    )
    title = item.get("title")
    time_info = item.get("time")
    updated = time_info.get("updated") if isinstance(time_info, Mapping) else None
    return s.SessionInfo(
        session_id=str(item["id"]),
        cwd=directory,
        title=title if isinstance(title, str) else None,
        updated_at=updated if isinstance(updated, str) else None,
    )
