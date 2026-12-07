"""HTTP error types and FastAPI exception handlers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from fastapi import Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from yoke.http.models.common import ErrorBody, ErrorEnvelope
from yoke.session.workspace import WorkspaceError


@dataclass(slots=True)
class ApiError(Exception):
    """Expected transport-facing application error."""

    status_code: int
    code: str
    message: str
    details: dict[str, object] | None = None


def session_not_found() -> ApiError:
    """Return the common missing-session response."""
    return ApiError(404, "session_not_found", "Session was not found.")


def session_busy(message: str = "Session must be idle for this operation.") -> ApiError:
    """Return the common idle-gate conflict response."""
    return ApiError(409, "session_busy", message)


_REQUEST_ID_SCOPE_KEY = "yoke.request_id"


def bind_request_id(request: Request, value: str) -> None:
    """Record the request trace identity for handlers and the response header."""
    request.scope[_REQUEST_ID_SCOPE_KEY] = value


def request_id(request: Request) -> str:
    """Return the request trace identity assigned by middleware."""
    return str(request.scope.get(_REQUEST_ID_SCOPE_KEY, "unknown"))


def error_response(
    request: Request,
    *,
    status_code: int,
    code: str,
    message: str,
    details: dict[str, object] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """Build the stable public error envelope."""
    privacy = request.app.state.event_service.privacy
    envelope = ErrorEnvelope(
        error=ErrorBody(
            code=code,
            message=privacy.text(message),
            details=privacy.data(details or {}),
            request_id=request_id(request),
        )
    )
    return JSONResponse(
        status_code=status_code,
        content=envelope.model_dump(mode="json", by_alias=True),
        headers=headers,
    )


async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    """Render a known application error without leaking implementation details."""
    return error_response(
        request,
        status_code=exc.status_code,
        code=exc.code,
        message=exc.message,
        details=exc.details,
    )


async def workspace_error_handler(
    request: Request, exc: WorkspaceError
) -> JSONResponse:
    """Keep predictable filesystem failures out of the ASGI exception path."""
    return error_response(
        request,
        status_code=409 if exc.code.startswith("session_") else 400,
        code=exc.code,
        message=str(exc),
        details=exc.details,
    )


async def validation_error_handler(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    """Normalize FastAPI validation failures into the Yoke envelope."""
    return error_response(
        request,
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        code="validation_error",
        message="Request validation failed.",
        details={
            "errors": [
                {"loc": error["loc"], "type": error["type"], "msg": error["msg"]}
                for error in exc.errors()
            ]
        },
    )
