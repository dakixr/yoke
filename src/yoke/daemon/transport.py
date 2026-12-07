"""Discovered daemon endpoints and transports (Unix socket or loopback TCP)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from yoke.daemon.paths import DaemonPaths
from yoke.daemon.uds import async_unix_transport, unix_transport


@dataclass(frozen=True, slots=True)
class TcpEndpoint:
    """Only the loopback address is accepted; the token never appears in repr."""

    port: int
    token: str = field(repr=False)

    def __post_init__(self) -> None:
        if not 0 < self.port <= 65535 or not self.token:
            raise ValueError("Daemon TCP transport needs a port and bearer token")


type Endpoint = Path | TcpEndpoint
type Timeout = httpx.Timeout | float

_UNIX_BASE_URL = "http://yoke/api/v1/"


@dataclass(frozen=True, slots=True)
class UnixTransport:
    """Peer-checked local Unix domain socket transport."""

    socket_path: Path

    @property
    def health_path(self) -> str:
        return "health"

    def exists(self) -> bool:
        return self.socket_path.exists()

    def client(self, *, timeout: Timeout) -> httpx.Client:
        return httpx.Client(
            transport=unix_transport(self.socket_path),
            base_url=_UNIX_BASE_URL,
            timeout=timeout,
            trust_env=False,
        )

    def async_client(self, *, timeout: Timeout) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=async_unix_transport(self.socket_path),
            base_url=_UNIX_BASE_URL,
            timeout=timeout,
            trust_env=False,
        )

    def refresh_endpoint(
        self,
        _paths: DaemonPaths,
        _discover: Callable[[DaemonPaths], Endpoint | None],
    ) -> Endpoint:
        return self.socket_path


@dataclass(frozen=True, slots=True)
class TcpTransport:
    """Loopback TCP transport authenticated by a bearer token."""

    endpoint: TcpEndpoint

    @property
    def health_path(self) -> str:
        return "capabilities"

    def exists(self) -> bool:
        return True

    @property
    def _base_url(self) -> str:
        return f"http://127.0.0.1:{self.endpoint.port}/api/v1/"

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.endpoint.token}"}

    def client(self, *, timeout: Timeout) -> httpx.Client:
        return httpx.Client(
            base_url=self._base_url,
            headers=self._headers,
            timeout=timeout,
            trust_env=False,
        )

    def async_client(self, *, timeout: Timeout) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._base_url,
            headers=self._headers,
            timeout=timeout,
            trust_env=False,
        )

    def refresh_endpoint(
        self,
        paths: DaemonPaths,
        discover: Callable[[DaemonPaths], Endpoint | None],
    ) -> Endpoint:
        # TCP restarts can select a new port and always rotate the token.
        return discover(paths) or self.endpoint


type DaemonTransport = UnixTransport | TcpTransport


def transport_for(endpoint: Endpoint) -> DaemonTransport:
    """Return the typed transport wrapper for a discovered daemon endpoint."""
    if isinstance(endpoint, TcpEndpoint):
        return TcpTransport(endpoint)
    return UnixTransport(endpoint)


def sync_client(endpoint: Endpoint, *, timeout: Timeout = 5.0) -> httpx.Client:
    """Open one client; Unix uses the peer-checked socket, TCP sends the token."""
    return transport_for(endpoint).client(timeout=timeout)


def async_client(endpoint: Endpoint, *, timeout: Timeout = 5.0) -> httpx.AsyncClient:
    """Open one authenticated async client for requests, events or leases."""
    return transport_for(endpoint).async_client(timeout=timeout)
