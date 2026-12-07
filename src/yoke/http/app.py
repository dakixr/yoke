"""FastAPI composition root for the process-wide Yoke HTTP API."""

from __future__ import annotations

import asyncio
import importlib
import logging
import secrets
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from yoke.daemon.app_state import DaemonAppState, install_daemon_state
from yoke.daemon.lifecycle import DaemonLifecycle
from yoke.http.errors import (
    ApiError,
    api_error_handler,
    bind_request_id,
    error_response,
    request_id,
    validation_error_handler,
    workspace_error_handler,
)
from yoke.http.reads.cache import SessionReadCache
from yoke.http.reads.message_index import SessionMessageIndex
from yoke.http.routes import (
    agent_run,
    catalog,
    client_session,
    command,
    daemon,
    event,
    filesystem,
    health,
    location,
    mcp,
    permission,
    process,
    prompt,
    question,
    session,
    skill,
    tool,
    tool_trace,
    upload,
    workspace,
)
from yoke.http.runtime.registry import (
    SessionAgentFactory,
    SessionRuntimeRegistry,
)
from yoke.http.services.agent_runs import AgentRunService
from yoke.http.services.catalog_service import CatalogService
from yoke.http.services.event_broker import EventService, GlobalEventBroker
from yoke.http.services.filesystem_service import FilesystemService
from yoke.http.services.human_input_service import HumanInputService
from yoke.http.services.location_service import LocationService
from yoke.http.services.mcp_service import McpService
from yoke.http.services.path_policy import PathPolicy
from yoke.http.services.pending_input_service import PendingInputService
from yoke.http.services.process_service import ProcessService
from yoke.http.services.session_service import SessionService
from yoke.http.services.skill_service import SkillService
from yoke.http.services.thread_settlement import ThreadSettlementService
from yoke.http.services.tool_service import ToolService
from yoke.http.services.tool_trace_service import ToolTraceService
from yoke.http.services.upload_service import UploadService
from yoke.http.web import install_web_routes
from yoke.session import SessionRecord, SessionStore
from yoke.session.admissions import AdmissionStore
from yoke.session.events import SessionEventJournal
from yoke.session.workspace import WorkspaceError

if TYPE_CHECKING:
    from yoke.agent.loop import RuntimeAgent

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class HttpAppSettings:
    """Injectable daemon settings used by production and contract tests."""

    auth_token: str | None
    session_directory: Path | None = None
    max_active_sessions: int = 50
    max_worker_threads: int | None = None
    agent_factory: SessionAgentFactory | None = None
    indexed_runtime_seed: bool = True
    # Set by ``yoke serve --daemon``: leases, idle exit and the peer-checked socket.
    daemon: DaemonLifecycle | None = None
    daemon_socket: str | None = None
    daemon_port: int | None = None


def create_app(settings: HttpAppSettings | None = None) -> FastAPI:
    """Create one process-wide Yoke API application."""
    configured = settings or HttpAppSettings(auth_token=None)
    services = _AppServices.build(configured)
    app = FastAPI(
        title="Yoke HTTP API",
        version="1",
        openapi_url="/api/v1/openapi.json",
        docs_url=None,
        redoc_url=None,
        lifespan=services.lifespan,
    )
    services.install_state(app, configured)
    _install_request_identity(app, services.lifecycle)
    _install_exception_handlers(app)
    for router in _ROUTERS:
        app.include_router(router, prefix="/api/v1")
    install_web_routes(app)
    return app


_ROUTERS: tuple[APIRouter, ...] = (
    health.router,
    client_session.router,
    agent_run.router,
    catalog.router,
    command.router,
    daemon.router,
    event.router,
    filesystem.router,
    location.router,
    mcp.router,
    permission.router,
    prompt.router,
    process.router,
    question.router,
    session.router,
    skill.router,
    tool_trace.router,
    tool.router,
    upload.router,
    workspace.router,
)


@dataclass(frozen=True, slots=True)
class _AppServices:
    """The daemon's long-lived services, wired once per application."""

    store: SessionStore
    broker: GlobalEventBroker
    journal: SessionEventJournal
    events: EventService
    uploads: UploadService
    pending_inputs: PendingInputService
    read_cache: SessionReadCache
    message_index: SessionMessageIndex
    session_service: SessionService
    runtime_registry: SessionRuntimeRegistry
    agent_runs: AgentRunService
    thread_settlement: ThreadSettlementService
    lifecycle: DaemonLifecycle | None

    @classmethod
    def build(cls, configured: HttpAppSettings) -> _AppServices:
        # The daemon composition root owns schema creation and upgrades. Library
        # readers and administration commands require an exact schema by default.
        store = SessionStore(configured.session_directory, migrate=True)
        broker = GlobalEventBroker()
        journal = SessionEventJournal(store.directory)
        events = EventService(journal, broker)
        admissions = AdmissionStore(store.directory)
        uploads = UploadService(store)
        pending_inputs = PendingInputService(store, admissions, events, uploads)
        read_cache = SessionReadCache(store)
        message_index = SessionMessageIndex(store)
        session_service = SessionService(
            store, events, read_cache=read_cache, message_index=message_index
        )
        runtime_registry = SessionRuntimeRegistry(
            store=store,
            pending_inputs=pending_inputs,
            events=events,
            agent_factory=configured.agent_factory or _build_http_session_agent,
            read_cache=read_cache,
            message_index=message_index,
            indexed_runtime_seed=configured.indexed_runtime_seed,
            max_active_sessions=configured.max_active_sessions,
            max_worker_threads=configured.max_worker_threads,
        )
        agent_runs = AgentRunService(runtime_registry, events)
        thread_settlement = ThreadSettlementService(session_service, runtime_registry)
        lifecycle = configured.daemon
        if lifecycle is not None:
            from yoke.daemon.work import DaemonWork

            lifecycle.bind_busy_probe(DaemonWork(store, runtime_registry).busy)
        return cls(
            store=store,
            broker=broker,
            journal=journal,
            events=events,
            uploads=uploads,
            pending_inputs=pending_inputs,
            read_cache=read_cache,
            message_index=message_index,
            session_service=session_service,
            runtime_registry=runtime_registry,
            agent_runs=agent_runs,
            thread_settlement=thread_settlement,
            lifecycle=lifecycle,
        )

    @asynccontextmanager
    async def lifespan(self, _app: FastAPI) -> AsyncGenerator[None]:
        """Run background maintenance for the app's lifetime, then shut down."""
        background = self._start_background()
        try:
            yield
        finally:
            for task in background:
                task.cancel()
            try:
                results = await asyncio.gather(*background, return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception):
                        LOGGER.error(
                            "Daemon background task failed during shutdown",
                            exc_info=result,
                        )
            finally:
                await self._close()

    def _start_background(self) -> list[asyncio.Task[None]]:
        agent_run_task = asyncio.create_task(self.agent_runs.watch())
        settlement_task = asyncio.create_task(self.thread_settlement.watch())
        maintenance_task = asyncio.create_task(
            _maintain_session_index(
                self.store,
                initial_delay_seconds=2 if self.store.has_session_index() else 0,
            )
        )
        runtime_import_task = asyncio.create_task(
            _warm_runtime_import(initial_delay_seconds=1.5)
        )
        background = [
            settlement_task,
            maintenance_task,
            runtime_import_task,
            agent_run_task,
        ]
        if self.lifecycle is not None:
            background.append(asyncio.create_task(self.lifecycle.watch()))
        return background

    async def _close(self) -> None:
        self.broker.close()
        try:
            await self.runtime_registry.close_runtimes()
        finally:
            self.agent_runs.close()
            try:
                self.session_service.close()
            finally:
                self.runtime_registry.shutdown_executor()

    def install_state(self, app: FastAPI, configured: HttpAppSettings) -> None:
        """Publish services on ``app.state`` for the route handlers."""
        state = app.state
        state.auth_token = configured.auth_token
        install_daemon_state(
            app,
            DaemonAppState(
                lifecycle=self.lifecycle,
                socket=configured.daemon_socket,
                port=configured.daemon_port,
            ),
        )
        state.server_instance_id = f"srv_{secrets.token_hex(8)}"
        state.event_broker = self.broker
        state.event_journal = self.journal
        state.event_service = self.events
        state.session_service = self.session_service
        state.thread_settlement_service = self.thread_settlement
        state.skill_service = SkillService(self.store)
        state.location_service = LocationService(self.store)
        state.human_input_service = HumanInputService(self.store, self.events)
        state.mcp_service = McpService(self.store, self.runtime_registry, self.events)
        state.catalog_service = CatalogService()
        state.pending_input_service = self.pending_inputs
        state.path_policy = PathPolicy()
        state.filesystem_service = FilesystemService(state.path_policy)
        state.runtime_registry = self.runtime_registry
        state.agent_run_service = self.agent_runs
        state.process_service = ProcessService(self.runtime_registry)
        state.tool_trace_service = ToolTraceService(
            self.store,
            self.runtime_registry,
            privacy=self.events.privacy,
            read_cache=self.read_cache,
            message_index=self.message_index,
        )
        state.tool_service = ToolService(self.store, self.runtime_registry)
        state.upload_service = self.uploads


def _install_request_identity(app: FastAPI, lifecycle: DaemonLifecycle | None) -> None:
    @app.middleware("http")
    async def request_identity(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        bind_request_id(
            request, request.headers.get("x-request-id") or f"req_{uuid4().hex}"
        )
        mutation = (
            lifecycle is not None
            and request.method in {"POST", "PUT", "PATCH", "DELETE"}
            and request.url.path.startswith("/api/v1/session")
            and not request.url.path.endswith(("/wait", "/drain"))
        )
        if lifecycle is not None and lifecycle.exit_reason is not None:
            return error_response(
                request,
                status_code=503,
                code="daemon_exiting",
                message="The daemon is shutting down; reconnect.",
            )
        if mutation and lifecycle is not None:
            lifecycle.begin_mutation()
        try:
            response = await call_next(request)
        finally:
            if mutation and lifecycle is not None:
                lifecycle.end_mutation()
        response.headers["X-Request-ID"] = request_id(request)
        return response


def _install_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        return await api_error_handler(request, exc)

    @app.exception_handler(WorkspaceError)
    async def handle_workspace_error(
        request: Request, exc: WorkspaceError
    ) -> JSONResponse:
        return await workspace_error_handler(request, exc)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        return await validation_error_handler(request, exc)

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(
        request: Request,
        exc: StarletteHTTPException,
    ) -> JSONResponse:
        code = "unauthorized" if exc.status_code == 401 else "http_error"
        return error_response(
            request,
            status_code=exc.status_code,
            code=code,
            message=str(exc.detail),
            headers=exc.headers,
        )


def _build_http_session_agent(record: SessionRecord) -> RuntimeAgent:
    """Import the CLI/provider runtime only when a session actually needs an agent."""
    from yoke.http.runtime.factory import build_http_session_agent

    return build_http_session_agent(record)


async def _maintain_session_index(
    store: SessionStore,
    *,
    initial_delay_seconds: float = 0,
) -> None:
    """Keep filesystem repair and retention work off HTTP request threads."""
    if initial_delay_seconds:
        await asyncio.sleep(initial_delay_seconds)
    force = True
    backoff = 5.0
    while True:
        try:
            await asyncio.to_thread(store.maintain_index, force=force)
        except Exception:
            LOGGER.exception("Session index maintenance failed; retrying")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)
        else:
            force = False
            backoff = 5.0
            await asyncio.sleep(5)


async def _warm_runtime_import(*, initial_delay_seconds: float) -> None:
    """Warm HTTP turn imports after first paint without blocking server startup."""
    if initial_delay_seconds:
        await asyncio.sleep(initial_delay_seconds)
    await asyncio.to_thread(importlib.import_module, "yoke.http.runtime.runtime")
