"""Sanitized failures for native API requests and optional capabilities."""

from __future__ import annotations

import httpx
from acp import RequestError

_ERROR_LABELS: tuple[tuple[type[BaseException], str], ...] = (
    (httpx.ConnectTimeout, "connection timeout"),
    (httpx.ReadTimeout, "read timeout"),
    (httpx.WriteTimeout, "write timeout"),
    (httpx.PoolTimeout, "connection pool timeout"),
    (httpx.TimeoutException, "timeout"),
    (httpx.ConnectError, "connection failure"),
    (httpx.RemoteProtocolError, "remote protocol failure"),
    (httpx.HTTPError, "transport failure"),
    (ValueError, "invalid JSON response"),
)
_SESSION_SUBROUTES = frozenset(
    {"prompt", "wait", "drain", "interrupt", "history", "message"}
)
_KNOWN_ROOTS = frozenset({"skill", "upload", "process", "agent-run", "openapi.json"})
_KNOWN_VERBS = frozenset({"GET", "POST", "PATCH", "DELETE"})


class NativeHttpError(RequestError):
    """Retain the status code without retaining a response body or credentials."""

    def __init__(self, status: int) -> None:
        super().__init__(-32001, f"Native HTTP error {status}")
        self.status = status


def _operation_name(path: str) -> str:
    # Never emit arbitrary path segments, session IDs, or query strings.
    parts = path.split("?", 1)[0].split("/")
    if len(parts) in (2, 3) and parts[0] == "session":
        sub = (
            f"/{parts[2]}" if len(parts) == 3 and parts[2] in _SESSION_SUBROUTES else ""
        )
        return "session" + sub
    return path if path in _KNOWN_ROOTS else "native request"


def native_request_failure(
    error: httpx.HTTPError | ValueError,
    *,
    method: str,
    path: str,
    elapsed: float,
) -> RequestError:
    """Describe a failed operation without echoing untrusted exception text."""
    reason = next(label for kind, label in _ERROR_LABELS if isinstance(error, kind))
    verb = method if method in _KNOWN_VERBS else "HTTP"
    return RequestError(
        -32001,
        f"Native HTTP {reason} during {verb} {_operation_name(path)} after {elapsed:.1f}s",
    )
