"""ACP agent backed by Yoke's process-wide native HTTP runtime."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING, Protocol, cast

from acp import RequestError
from acp import schema as s

from yoke._version import __version__
from yoke.acp import model_state as ms
from yoke.acp.catalog import discover
from yoke.acp.native import NativeClient, fail
from yoke.acp.notifications import SessionNotifications
from yoke.acp.sessions import MODES, SessionLifecycle
from yoke.acp.state import AcpSession, ActiveTurn, ModelCatalog, SessionUpdate
from yoke.acp.turns import prompt as run_prompt
from yoke.daemon.client import DaemonIncompatible
from yoke.daemon.protocol import require_capabilities

if TYPE_CHECKING:
    from acp.interfaces import Client

type AcpMcpServer = s.HttpMcpServer | s.SseMcpServer | s.AcpMcpServer | s.McpServerStdio
type AcpPromptBlock = (
    s.TextContentBlock
    | s.ImageContentBlock
    | s.AudioContentBlock
    | s.ResourceContentBlock
    | s.EmbeddedResourceContentBlock
)


class AcpConnection(Protocol):
    """The client callbacks the bridge uses; updates and tool calls are wire dicts."""

    async def session_update(self, session_id: str, update: SessionUpdate) -> None: ...

    async def request_permission(
        self,
        session_id: str,
        tool_call: dict[str, object],
        options: list[s.PermissionOption],
    ) -> s.RequestPermissionResponse: ...

    async def create_elicitation(
        self, message: str, mode: s.ElicitationFormSessionMode
    ) -> s.CreateElicitationResponse: ...


class YokeAcpAgent:
    """Translate ACP session operations into native Yoke HTTP operations."""

    def __init__(self, native: NativeClient) -> None:
        self.native = native
        self.catalogs: dict[str, ModelCatalog] = {}
        self.catalog: ModelCatalog = {}
        self.default_model: str | None = None
        self.sessions: dict[str, AcpSession] = {}
        self.busy: set[str] = set()
        self.active: dict[str, ActiveTurn] = {}
        self.conn: AcpConnection | None = None
        self.lifecycle = SessionLifecycle(self)
        self.notifications = SessionNotifications(self)

    def on_connect(self, conn: AcpConnection | Client) -> None:
        """Capture the ACP client connection for session notifications."""
        # ``acp.Client`` types updates as schema models, but it validates each
        # notification through pydantic, so the wire dicts the bridge sends work.
        self.conn = cast("AcpConnection", conn)

    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: s.ClientCapabilities | None = None,
        client_info: s.Implementation | None = None,
        **_kwargs: object,
    ) -> s.InitializeResponse:
        """Advertise Yoke and its authoritative ready model catalog."""
        del protocol_version, client_info
        workspace = _client_workspace(client_capabilities)
        try:
            async with asyncio.timeout(10):
                self.catalog, self.default_model = await discover(self.native)
                capabilities = await self.native.record("GET", "capabilities")
                require_capabilities(capabilities)
                skills = await self.native.skills(workspace) if workspace else []
        except DaemonIncompatible as exc:
            raise fail(str(exc)) from None
        except TimeoutError:
            raise fail("Native initialization timed out") from None
        return s.InitializeResponse(
            protocol_version=1,
            agent_info=s.Implementation(name="yoke", version=__version__),
            auth_methods=[],
            agent_capabilities=s.AgentCapabilities(
                load_session=True,
                session_capabilities=s.SessionCapabilities(
                    resume=s.SessionResumeCapabilities(),
                    close=s.SessionCloseCapabilities(),
                    list=s.SessionListCapabilities(),
                    fork=s.SessionForkCapabilities(),
                    additional_directories=s.SessionAdditionalDirectoriesCapabilities(),
                ),
                mcp_capabilities=s.McpCapabilities(http=True),
                prompt_capabilities=s.PromptCapabilities(
                    image=True, embedded_context=True
                ),
            ),
            field_meta={
                "yoke": {
                    "protocol": 1,
                    "ready": True,
                    "workerDrain": True,
                    "models": list(self.catalog.values()),
                    "defaultModel": self.default_model,
                    "skills": [
                        {
                            "name": skill["name"],
                            "description": skill["description"],
                            "path": skill["sourcePath"],
                            "enabled": True,
                        }
                        for skill in skills
                    ],
                }
            },
        )

    async def authenticate(
        self, method_id: str, **_kwargs: object
    ) -> s.AuthenticateResponse:
        """Verify that the configured native daemon accepts the bearer credential."""
        if method_id != "yoke":
            raise RequestError(-32602, "Unsupported authentication method")
        await self.native.data("GET", "session/active")
        return s.AuthenticateResponse()

    def config_options(self, session_id: str) -> list[s.SessionConfigOptionSelect]:
        """Return typed ACP model, reasoning, and mode controls for one session."""
        selection = self.sessions[session_id]
        catalog = self.catalogs[session_id]
        mode_value = str(
            self.lifecycle.configs.get(session_id, {}).get("mode", "full-access")
        )
        result = [
            s.SessionConfigOptionSelect(
                type="select",
                id="model",
                name="Model",
                category="model",
                current_value=selection.model,
                options=[
                    s.SessionConfigSelectOption(value=model["id"], name=model["name"])
                    for model in catalog.values()
                ],
            ),
            s.SessionConfigOptionSelect(
                type="select",
                id="mode",
                name="Mode",
                category="mode",
                current_value=mode_value,
                options=[
                    s.SessionConfigSelectOption(value=key, name=value)
                    for key, value in MODES.items()
                ],
            ),
        ]
        efforts = catalog[selection.model]["reasoningEfforts"]
        if efforts:
            result.insert(
                1,
                s.SessionConfigOptionSelect(
                    type="select",
                    id="reasoningEffort",
                    name="Reasoning effort",
                    category="thought_level",
                    current_value=selection.effort or efforts[0],
                    options=[
                        s.SessionConfigSelectOption(value=effort, name=effort)
                        for effort in efforts
                    ],
                ),
            )
        return result

    def options(self, session_id: str) -> list[dict[str, object]]:
        """Return serialized ACP config options for notifications and commands."""
        return [
            option.model_dump(mode="json", by_alias=True, exclude_none=True)
            for option in self.config_options(session_id)
        ]

    def remember(
        self,
        session_id: str,
        data: Mapping[str, object],
        catalog: ModelCatalog,
        default: str,
    ) -> None:
        """Validate and cache native model selection for an ACP session."""
        raw_selection = data.get("selection")
        selection = raw_selection if isinstance(raw_selection, Mapping) else {}
        model = ":".join(str(selection.get(k) or "") for k in ("provider", "model"))
        if model == ":":
            model = default
        if model not in catalog:
            raise fail("Native session model is not available in the ready catalog")
        raw_effort = selection.get("reasoningEffort")
        effort = (
            raw_effort
            if isinstance(raw_effort, str) and raw_effort
            else catalog[model]["defaultReasoningEffort"]
        )
        if effort is not None and effort not in catalog[model]["reasoningEfforts"]:
            raise fail("Native session reasoning effort is unsupported by its model")
        self.catalogs[session_id] = catalog
        self.sessions[session_id] = AcpSession(model=model, effort=effort)

    @asynccontextmanager
    async def exclusive(self, session_id: str) -> AsyncGenerator[None]:
        """Serialize operations within this peer; daemon admission owns shared work."""
        if session_id in self.busy:
            raise fail("Session already has an in-flight operation")
        self.busy.add(session_id)
        try:
            yield
        finally:
            self.busy.remove(session_id)

    def known(self, session_id: str) -> None:
        if session_id not in self.sessions:
            raise fail("Load or resume the native session first")

    async def discover(self, cwd: str) -> tuple[ModelCatalog, str]:
        return await discover(self.native, cwd)

    async def new_session(
        self,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[AcpMcpServer] | None = None,
        **_kwargs: object,
    ) -> ms.NewSessionResponse:
        return await self.lifecycle.new(cwd, mcp_servers, additional_directories)

    async def load_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: list[AcpMcpServer] | None = None,
        additional_directories: list[str] | None = None,
        **_kwargs: object,
    ) -> ms.LoadSessionResponse:
        config_options, models, modes = await self.lifecycle.restore(
            session_id, cwd, mcp_servers, additional_directories, replay=True
        )
        return ms.LoadSessionResponse(
            config_options=config_options, models=models, modes=modes
        )

    async def resume_session(
        self,
        session_id: str,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[AcpMcpServer] | None = None,
        **_kwargs: object,
    ) -> ms.ResumeSessionResponse:
        config_options, models, modes = await self.lifecycle.restore(
            session_id, cwd, mcp_servers, additional_directories, replay=False
        )
        return ms.ResumeSessionResponse(
            config_options=config_options, models=models, modes=modes
        )

    async def list_sessions(
        self, cwd: str | None = None, cursor: str | None = None, **_kwargs: object
    ) -> s.ListSessionsResponse:
        return await self.lifecycle.list_sessions(cwd, cursor)

    async def fork_session(
        self,
        session_id: str,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[AcpMcpServer] | None = None,
        **_kwargs: object,
    ) -> ms.ForkSessionResponse:
        return await self.lifecycle.fork(
            session_id, cwd, mcp_servers, additional_directories
        )

    async def close_session(
        self, session_id: str, **_kwargs: object
    ) -> s.CloseSessionResponse:
        await self.lifecycle.close(session_id)
        return s.CloseSessionResponse()

    async def ext_method(
        self, method: str, params: Mapping[str, object]
    ) -> dict[str, object]:
        del params
        raise RequestError(-32601, f"Unsupported ACP extension method: {method}")

    async def ext_notification(self, method: str, params: Mapping[str, object]) -> None:
        del method, params

    async def set_config_option(
        self,
        config_id: str,
        session_id: str,
        value: str | bool,
        **_kwargs: object,
    ) -> s.SetSessionConfigOptionResponse:
        self.known(session_id)
        async with self.exclusive(session_id):
            return await self.set_config_option_unlocked(config_id, session_id, value)

    async def set_config_option_unlocked(
        self, config_id: str, session_id: str, value: str | bool
    ) -> s.SetSessionConfigOptionResponse:
        if config_id == "mode":
            await self.lifecycle.mode(session_id, value)
        elif config_id in ("model", "reasoningEffort"):
            await self._update_selection(config_id, session_id, value)
        else:
            raise RequestError(-32602, "Unsupported config option or model")
        await self.update(
            session_id,
            {
                "sessionUpdate": "config_option_update",
                "configOptions": self.options(session_id),
            },
        )
        return s.SetSessionConfigOptionResponse(
            config_options=list(self.config_options(session_id))
        )

    async def _update_selection(
        self, config_id: str, session_id: str, value: str | bool
    ) -> None:
        if not isinstance(value, str):
            raise RequestError(-32602, "Unsupported config value")
        catalog = self.catalogs[session_id]
        current = self.sessions[session_id]
        if config_id == "model":
            if value not in catalog:
                raise RequestError(-32602, "Unsupported model")
            next_model, next_effort = value, catalog[value]["defaultReasoningEffort"]
        else:
            if value not in catalog[current.model]["reasoningEfforts"]:
                raise RequestError(-32602, "Unsupported reasoning effort")
            next_model, next_effort = current.model, value
        provider, model = next_model.split(":", 1)
        await self.native.assert_idle(session_id)
        await self.native.data(
            "POST",
            self.native.path(session_id, "/selection"),
            json={
                "provider": provider,
                "model": model,
                "reasoningEffort": next_effort,
            },
        )
        self.sessions[session_id] = AcpSession(model=next_model, effort=next_effort)

    async def set_session_mode(
        self, session_id: str, mode_id: str, **_kwargs: object
    ) -> s.SetSessionModeResponse:
        await self.set_config_option("mode", session_id, mode_id)
        return s.SetSessionModeResponse()

    async def update(self, session_id: str, update: SessionUpdate) -> None:
        if self.conn is None:
            raise fail("ACP client connection is unavailable")
        await self.conn.session_update(session_id=session_id, update=update)

    async def prompt(
        self,
        session_id: str,
        prompt: Sequence[AcpPromptBlock | Mapping[str, object]],
        **kwargs: object,
    ) -> s.PromptResponse:
        """Run a command or a turn. Blocks may be schema models or wire dicts."""
        self.known(session_id)
        from yoke.acp.commands import run_command

        response = await run_command(self, session_id, prompt)
        if response is not None:
            return response
        return await run_prompt(self, session_id, prompt, kwargs)

    async def cancel(self, session_id: str, **_kwargs: object) -> None:
        if work := self.active.get(session_id):
            work.cancel = True
            work.wake.set()
            await work.done.wait()

    async def close(self) -> None:
        """Cancel owned prompt handlers and close the native client."""
        tasks = [item.task for item in self.active.values() if item.task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.notifications.close()
        for session_id in list(self.lifecycle.configs):
            with suppress(RequestError):
                await self.lifecycle.close(session_id)
        await self.native.close()


def _client_workspace(capabilities: s.ClientCapabilities | None) -> str | None:
    meta = capabilities.field_meta if capabilities else None
    yoke_meta = meta.get("yoke") if isinstance(meta, Mapping) else None
    cwd = yoke_meta.get("cwd") if isinstance(yoke_meta, Mapping) else None
    return cwd if isinstance(cwd, str) else None
