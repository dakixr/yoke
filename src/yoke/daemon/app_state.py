"""Typed daemon facts the HTTP app publishes for its route handlers."""

from __future__ import annotations

from dataclasses import dataclass

from starlette.applications import Starlette
from starlette.requests import Request

from yoke.daemon.lifecycle import DaemonLifecycle


@dataclass(frozen=True, slots=True)
class DaemonAppState:
    """How this process serves the daemon; empty outside ``yoke serve --daemon``."""

    lifecycle: DaemonLifecycle | None = None
    socket: str | None = None
    port: int | None = None


def install_daemon_state(app: Starlette, state: DaemonAppState) -> None:
    """Publish the daemon state once, while the app is built."""
    app.state.yoke_daemon = state


def daemon_state(request: Request) -> DaemonAppState:
    """Read the daemon state the app was built with."""
    state: DaemonAppState = request.app.state.yoke_daemon
    return state
