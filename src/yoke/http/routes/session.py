"""Session repository, message, and tree routes."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request

from yoke.agent.provider_transition import ContextWindowTooSmallError
from yoke.http.auth import require_auth
from yoke.http.errors import ApiError
from yoke.http.models.session import (
    ContextResponse,
    MessageListResponse,
    MessageResponse,
    SessionActiveResponse,
    SessionCompactionData,
    SessionCompactionRequest,
    SessionCompactionResponse,
    SessionCreateRequest,
    SessionCreateResponse,
    SessionForkRequest,
    SessionListResponse,
    SessionPatchRequest,
    SessionResponse,
    SessionSelection,
    SessionSelectionRequest,
    SessionSelectionResponse,
    SessionSelectionResult,
    TreeEntryPatchRequest,
    TreeEntryPatchResponse,
    TreeNavigateRequest,
    TreeNavigateResponse,
    TreeNavigationPreviewResponse,
    TreeResponse,
)
from yoke.http.runtime.registry import SessionRuntimeRegistry
from yoke.http.services.session_service import SessionService
from yoke.session.origins import SessionOrigin

router = APIRouter(dependencies=[Depends(require_auth)])


def _service(request: Request) -> SessionService:
    return request.app.state.session_service


def _runtimes(request: Request) -> SessionRuntimeRegistry:
    return request.app.state.runtime_registry


@router.get("/session", response_model=SessionListResponse, operation_id="listSessions")
def list_sessions(
    request: Request,
    directory: str | None = Query(default=None),
    search: str | None = Query(default=None),
    origin: Annotated[SessionOrigin | None, Query()] = None,
    pinned: bool | None = Query(default=None),
    archived: bool | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    order: Literal[
        "updatedDesc",
        "updatedAsc",
        "createdDesc",
        "createdAsc",
        "lastUserDesc",
        "lastUserAsc",
    ] = Query(default="updatedDesc"),
    cursor: str | None = Query(default=None),
) -> SessionListResponse:
    return _service(request).list_sessions(
        directory=directory,
        search=search,
        origin=origin,
        pinned=pinned,
        archived=archived,
        limit=limit,
        order=order,
        cursor=cursor,
    )


@router.post(
    "/session", response_model=SessionCreateResponse, operation_id="createSession"
)
async def create_session(
    request: Request, body: SessionCreateRequest
) -> SessionCreateResponse:
    from yoke.http.runtime.persistence import run_blocking
    from yoke.http.services.session_startup import SessionStartup

    service = _service(request)
    registry = _runtimes(request)
    info = await run_blocking(registry.storage_executor, service.create_session, body)
    report = None
    if body.startup or body.skills:
        try:
            runtime = registry.get_or_start(info.id)
            async with runtime.gate:
                runtime.activity.require_idle()
                report = await run_blocking(
                    registry.executor,
                    SessionStartup(
                        service.store, request.app.state.event_service.privacy
                    ).initialize,
                    info.id,
                    body,
                )
        except ValueError as exc:
            raise ApiError(
                400,
                "session_startup_failed",
                request.app.state.event_service.privacy.text(str(exc)),
            ) from exc
        info = await run_blocking(
            registry.storage_executor, service.get_session, info.id
        )
    if body.client is not None:
        await registry.get_or_start(info.id).operations.configure_client(
            body.client, request.app.state.human_input_service
        )
    return SessionCreateResponse(data=info, startup=report)


@router.get(
    "/session/active",
    response_model=SessionActiveResponse,
    operation_id="activeSessions",
)
async def active_sessions(request: Request) -> SessionActiveResponse:
    registry: SessionRuntimeRegistry = request.app.state.runtime_registry
    return SessionActiveResponse(data=await registry.active_snapshot())


@router.get(
    "/session/{session_id}",
    response_model=SessionResponse,
    operation_id="getSession",
)
def get_session(request: Request, session_id: str) -> SessionResponse:
    return SessionResponse(data=_service(request).get_session(session_id))


@router.patch(
    "/session/{session_id}",
    response_model=SessionResponse,
    operation_id="patchSession",
)
async def patch_session(
    request: Request,
    session_id: str,
    body: SessionPatchRequest,
) -> SessionResponse:
    return SessionResponse(
        data=await _service(request).patch(_runtimes(request), session_id, body)
    )


@router.post(
    "/session/{session_id}/fork",
    response_model=SessionResponse,
    operation_id="forkSession",
)
def fork_session(
    request: Request,
    session_id: str,
    body: SessionForkRequest,
) -> SessionResponse:
    return SessionResponse(data=_service(request).fork_session(session_id, body))


@router.post(
    "/session/{session_id}/selection",
    response_model=SessionSelectionResponse,
    operation_id="selectSessionModel",
)
async def select_session_model(
    request: Request,
    session_id: str,
    body: SessionSelectionRequest,
) -> SessionSelectionResponse:
    try:
        state = (
            await _runtimes(request)
            .get_or_start(session_id)
            .select_model(
                provider_name=body.provider,
                model_id=body.model,
                reasoning_effort=body.reasoning_effort,
            )
        )
    except ContextWindowTooSmallError as exc:
        raise ApiError(
            409,
            "model_context_too_small",
            (
                f"Cannot switch to {body.model}. This session still needs about "
                f"{exc.input_tokens:,} input tokens after automatic compaction, "
                f"but the model allows about {exc.max_input_tokens:,} input tokens "
                f"within its {exc.context_window_tokens:,}-token context window. "
                "The current model was not changed."
            ),
            {
                "provider": body.provider,
                "model": body.model,
                "inputTokens": exc.input_tokens,
                "maxInputTokens": exc.max_input_tokens,
                "contextWindowTokens": exc.context_window_tokens,
            },
        ) from exc
    return SessionSelectionResponse(
        data=SessionSelectionResult(
            effective=SessionSelection(
                provider=state.provider_name,
                model=state.model_id,
                reasoning_effort=state.reasoning_effort,
            )
        )
    )


@router.post(
    "/session/{session_id}/compact",
    response_model=SessionCompactionResponse,
    status_code=202,
    operation_id="compactSession",
)
async def compact_session(
    request: Request,
    session_id: str,
    body: SessionCompactionRequest,
) -> SessionCompactionResponse:
    del body
    operation_id = await _runtimes(request).get_or_start(session_id).compact()
    return SessionCompactionResponse(
        data=SessionCompactionData(operation_id=operation_id)
    )


@router.post(
    "/session/{session_id}/title/regenerate",
    response_model=SessionResponse,
    operation_id="regenerateSessionTitle",
)
async def regenerate_session_title(
    request: Request,
    session_id: str,
) -> SessionResponse:
    service = _service(request)
    runtimes = _runtimes(request)
    runtimes.cancel_automatic_title(session_id)
    title = await runtimes.regenerate_title(session_id)
    return SessionResponse(
        data=await service.patch(runtimes, session_id, SessionPatchRequest(title=title))
    )


@router.get(
    "/session/{session_id}/message",
    response_model=MessageListResponse,
    operation_id="listSessionMessages",
)
def list_messages(
    request: Request,
    session_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    order: Literal["asc", "desc"] = Query(default="desc"),
    cursor: str | None = Query(default=None),
    branch: Literal["active"] = Query(default="active"),
) -> MessageListResponse:
    del branch
    return _service(request).messages(
        session_id,
        limit=limit,
        order=order,
        cursor=cursor,
    )


@router.get(
    "/session/{session_id}/message/{message_id}",
    response_model=MessageResponse,
    operation_id="getSessionMessage",
)
def get_message(
    request: Request,
    session_id: str,
    message_id: str,
) -> MessageResponse:
    return _service(request).message(session_id, message_id)


@router.get(
    "/session/{session_id}/context",
    response_model=ContextResponse,
    operation_id="getSessionContext",
)
def get_context(
    request: Request,
    session_id: str,
    include_system: bool = Query(default=False, alias="includeSystem"),
    include_tool_results: bool = Query(default=True, alias="includeToolResults"),
    limit: int = Query(default=100, ge=1, le=1000),
    max_chars: int = Query(default=500_000, ge=1_000, le=2_000_000, alias="maxChars"),
) -> ContextResponse:
    return _service(request).context(
        session_id,
        include_system=include_system,
        include_tool_results=include_tool_results,
        limit=limit,
        max_chars=max_chars,
    )


@router.get(
    "/session/{session_id}/tree",
    response_model=TreeResponse,
    operation_id="getSessionTree",
)
def get_tree(
    request: Request,
    session_id: str,
    limit: int = Query(default=200, ge=1, le=2000),
    cursor: str | None = Query(default=None),
) -> TreeResponse:
    return _service(request).tree(session_id, limit=limit, cursor=cursor)


@router.get(
    "/session/{session_id}/tree/navigation-preview",
    response_model=TreeNavigationPreviewResponse,
    operation_id="previewSessionTreeNavigation",
)
def preview_tree_navigation(
    request: Request,
    session_id: str,
    target_id: str = Query(alias="targetID"),
    include_abandoned: bool = Query(default=True, alias="includeAbandoned"),
) -> TreeNavigationPreviewResponse:
    return _service(request).navigation_preview(
        session_id,
        target_id=target_id,
        include_abandoned=include_abandoned,
    )


@router.post(
    "/session/{session_id}/tree/navigate",
    response_model=TreeNavigateResponse,
    operation_id="navigateSessionTree",
)
async def navigate_tree(
    request: Request,
    session_id: str,
    body: TreeNavigateRequest,
) -> TreeNavigateResponse:
    registry: SessionRuntimeRegistry = request.app.state.runtime_registry
    service = _service(request)
    return await registry.get_or_start(session_id).idle_mutation(
        lambda: service.navigate_tree(session_id, body),
    )


@router.patch(
    "/session/{session_id}/tree/{entry_id}",
    response_model=TreeEntryPatchResponse,
    operation_id="patchSessionTreeEntry",
)
async def patch_tree_entry(
    request: Request,
    session_id: str,
    entry_id: str,
    body: TreeEntryPatchRequest,
) -> TreeEntryPatchResponse:
    registry: SessionRuntimeRegistry = request.app.state.runtime_registry
    service = _service(request)
    return await registry.get_or_start(session_id).idle_mutation(
        lambda: service.set_tree_label(
            session_id,
            entry_id,
            expected_revision=body.expected_revision,
            label=body.label,
        ),
    )
