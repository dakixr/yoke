"""HTTPX transports for the daemon's Unix socket.

The socket carries plain HTTP, but HTTPX builds a TLS context for every
transport, loading the system CA bundle (about 12 ms) each time. Clients open a
transport per request, so they share one context instead. No TLS handshake ever
happens on these transports, so the shared context is never used to connect.
"""

from __future__ import annotations

import asyncio
import ssl
import types
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Any

import httpx


@cache
def _shared_context() -> ssl.SSLContext:
    return ssl.create_default_context()


def unix_transport(socket_path: Path | str, **kwargs: Any) -> httpx.HTTPTransport:
    """Return a synchronous transport bound to *socket_path*."""
    return httpx.HTTPTransport(uds=str(socket_path), verify=_shared_context(), **kwargs)


def async_unix_transport(
    socket_path: Path | str, **kwargs: Any
) -> httpx.AsyncHTTPTransport:
    """Return an asynchronous transport bound to *socket_path*."""
    return httpx.AsyncHTTPTransport(
        uds=str(socket_path), verify=_shared_context(), **kwargs
    )


def ignore_cancelled_socket_wakeups(loop: asyncio.AbstractEventLoop) -> None:
    """Drop anyio's harmless wakeup of an already-cancelled Unix-socket read.

    anyio waits for socket readiness with ``loop.add_reader(sock, f.set_result,
    None)`` and removes the reader in a done callback. When the waiting task is
    cancelled in the same loop iteration the socket becomes ready, the reader
    still fires and ``set_result`` raises ``InvalidStateError`` on the cancelled
    future. asyncio then prints that traceback, for example on a headless
    client's stderr as it detaches. Every other error reaches the default handler.
    """

    def handle(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        if not _cancelled_future_wakeup(context):
            loop.default_exception_handler(context)

    loop.set_exception_handler(handle)


def _cancelled_future_wakeup(context: Mapping[str, object]) -> bool:
    handle = context.get("handle")
    if not isinstance(context.get("exception"), asyncio.InvalidStateError):
        return False
    if not isinstance(handle, asyncio.Handle):
        return False
    # asyncio has no public accessor for the callback a handle failed in.
    callback: object = getattr(handle, "_callback", None)
    if not isinstance(callback, (types.BuiltinMethodType, types.MethodType)):
        return False
    target = callback.__self__
    return (
        callback.__name__ == "set_result"
        and isinstance(target, asyncio.Future)
        and target.cancelled()
    )
