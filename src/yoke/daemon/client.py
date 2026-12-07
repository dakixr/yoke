"""Discover and attach CLI and ACP clients to the shared per-user daemon.

Unix uses its peer-checked socket; Windows uses the recorded loopback port and
bearer token. Apply the same version-skew policy before returning either.
"""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast

import httpx

from yoke._json import JsonObject
from yoke.daemon.build import build_id, fresh_build_id, newer_release, protocol_version
from yoke.daemon.identity import identity_proof
from yoke.daemon.instance import DaemonInfo, daemon_alive, read_info
from yoke.daemon.log import DETACHED_ENV, open_spawn_log, startup_error
from yoke.daemon.paths import DaemonPaths
from yoke.daemon.transport import Endpoint, TcpEndpoint, sync_client, transport_for
from yoke.session.repository.utils import default_database_path

SPAWN_TIMEOUT_SECONDS = 5.0

type SkewAction = Literal["attach", "restart", "warn", "refuse"]

# Explicit configuration only: never inherit arbitrary YOKE_* credentials,
# attachment policy, or run attribution into a process shared by all clients.
_SPAWN_ENV_NAMES = frozenset(
    {
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "YOKE_DISABLE_TLS",
        "HOME",
        "USERPROFILE",
        "PATH",
        "LANG",
        "TMPDIR",
        "TEMP",
        "TMP",
        "XDG_RUNTIME_DIR",
        "SYSTEMROOT",
        "COMSPEC",
        "YOKE_DB_PATH",
        "YOKE_SESSION_DIR",
        "YOKE_HTTP_SESSION_DIR",
        "YOKE_DAEMON_PORT",
        "YOKE_DAEMON_IDLE_GRACE",
        "YOKE_DAEMON_BUILD_ID",
        "YOKE_DAEMON_PROTOCOL",
    }
)


class DaemonUnavailable(RuntimeError):
    """No daemon answered, and none could be started in time."""


class DaemonIncompatible(RuntimeError):
    """A busy daemon speaks a protocol this client cannot use."""


@dataclass(frozen=True, slots=True)
class DaemonHandle:
    """An attached daemon: where it listens and what the client was told."""

    socket: Endpoint
    pid: int
    build_id: str
    protocol_version: str
    warning: str | None = None


class DaemonStatus(TypedDict):
    """The ``GET /daemon`` fields that discovery and version skew read."""

    pid: int
    buildID: str
    protocolVersion: str
    busy: bool
    # Daemons older than the shared-database release omit the path.
    databasePath: NotRequired[str | None]


class SpawnOptions(TypedDict, total=False):
    creationflags: int
    start_new_session: bool


def unix_client(socket_path: Endpoint, *, timeout: float = 5.0) -> httpx.Client:
    """Return a local API client, preserving the historical Unix helper name."""
    return sync_client(socket_path, timeout=timeout)


def spawn_environment(values: Mapping[str, str]) -> dict[str, str]:
    """Copy daemon configuration and OS basics, removing activated venv paths."""
    result = {
        key: value
        for key, value in values.items()
        if key.upper() in _SPAWN_ENV_NAMES or key.upper().startswith("LC_")
    }
    for name in ("YOKE_DB_PATH", "YOKE_SESSION_DIR", "YOKE_HTTP_SESSION_DIR"):
        if result.get(name):
            result[name] = str(Path(result[name]).expanduser().resolve())
    virtual_paths = {
        os.path.normcase(str(Path(prefix) / directory))
        for name in ("VIRTUAL_ENV", "CONDA_PREFIX")
        if (prefix := values.get(name))
        for directory in ("bin", "Scripts")
    }
    if "PATH" in result and virtual_paths:
        result["PATH"] = os.pathsep.join(
            part
            for part in result["PATH"].split(os.pathsep)
            if os.path.normcase(part.rstrip("/\\")) not in virtual_paths
        )
    result[DETACHED_ENV] = "1"
    return result


def skew_action(
    *,
    client_build: str,
    client_protocol: str,
    daemon_build: str,
    daemon_protocol: str,
    busy: bool,
    disk_build: str | None = None,
) -> SkewAction:
    """Decide how a client attaches to a daemon built from other code."""
    if client_build == daemon_build and client_protocol == daemon_protocol:
        return "attach"
    if not busy and newer_release(disk_build or client_build, daemon_build):
        return "restart"
    return "warn" if client_protocol == daemon_protocol else "refuse"


def _find_tcp_daemon(paths: DaemonPaths, info: DaemonInfo | None) -> Endpoint | None:
    if info is None or info.port is None or not info.token or not daemon_alive(paths):
        return None
    try:
        endpoint = TcpEndpoint(info.port, info.token)
    except ValueError:
        return None
    if not _verified_tcp(endpoint):
        if info.protocol_version != protocol_version():
            raise DaemonIncompatible(
                "The running Yoke daemon cannot prove its TCP identity with "
                f"protocol {info.protocol_version}. Upgrade and restart that "
                "daemon explicitly before attaching this client."
            )
        return None
    return endpoint if _healthy(endpoint) else None


def _find_unix_daemon(paths: DaemonPaths, info: DaemonInfo | None) -> Endpoint | None:
    candidates = [paths.socket]
    if info is not None and Path(info.socket) != paths.socket:
        candidates.append(Path(info.socket))
    for candidate in candidates:
        if _healthy(candidate):
            return candidate
    return None


def find_daemon(paths: DaemonPaths | None = None) -> Endpoint | None:
    """Return a healthy local endpoint, authenticating Windows TCP discovery."""
    paths = paths or DaemonPaths.default()
    info = read_info(paths)
    if sys.platform == "win32":
        return _find_tcp_daemon(paths, info)
    return _find_unix_daemon(paths, info)


def spawn_options() -> SpawnOptions:
    """Detach without a console on Windows, preserving POSIX session creation."""
    if sys.platform == "win32":
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP, also testable on Unix.
        return {"creationflags": 0x00000008 | 0x00000200}
    return {"start_new_session": True}


def spawn_daemon(paths: DaemonPaths | None = None) -> subprocess.Popen[bytes]:
    """Start a detached ``yoke serve --daemon`` logging to ``~/.yoke/run``."""
    paths = paths or DaemonPaths.default()
    paths.ensure()
    with open_spawn_log(paths.log) as log:
        process = subprocess.Popen(
            # -P: never import from the working directory.
            [sys.executable, "-P", "-m", "yoke", "serve", "--daemon"],
            text=False,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            **spawn_options(),
            close_fds=True,
            cwd=paths.state_dir,
            env=spawn_environment(os.environ),
        )
    threading.Thread(
        target=process.wait, name="yoke-daemon-reaper", daemon=True
    ).start()
    return process


def _fetch_status(endpoint: Endpoint) -> DaemonStatus:
    with unix_client(endpoint) as client:
        status = cast(DaemonStatus, _data(client.get("daemon")))
    _check_database(status)
    return status


def _decide_action(status: DaemonStatus, *, allow_restart: bool) -> SkewAction:
    action = skew_action(
        client_build=build_id(),
        disk_build=fresh_build_id(),
        client_protocol=protocol_version(),
        daemon_build=status["buildID"],
        daemon_protocol=status["protocolVersion"],
        busy=bool(status["busy"]),
    )
    if action == "restart" and not allow_restart:
        return "warn" if status["protocolVersion"] == protocol_version() else "refuse"
    return action


def _build_handle(
    endpoint: Endpoint, status: DaemonStatus, action: SkewAction
) -> DaemonHandle:
    if action == "refuse":
        raise DaemonIncompatible(
            f"The running Yoke daemon ({status['buildID']}, protocol "
            f"{status['protocolVersion']}) is incompatible with this "
            f"client ({build_id()}, protocol {protocol_version()}). "
            "Upgrade/restart the older client or daemon explicitly, or retry once "
            "turns finish if a newer on-disk release is available."
        )
    if status.get("databasePath") is None:
        raise DaemonIncompatible(
            "The running Yoke daemon does not report its database path. "
            "Upgrade and restart the daemon before attaching."
        )
    warning = (
        f"Yoke daemon runs {status['buildID']}, this client is {build_id()}; "
        "attached with compatible protocol. Automatic restart requires a newer "
        "release on disk; align client and daemon versions to remove this warning."
        if action == "warn"
        else None
    )
    return DaemonHandle(
        socket=endpoint,
        pid=int(status["pid"]),
        build_id=status["buildID"],
        protocol_version=status["protocolVersion"],
        warning=warning,
    )


def connect_or_spawn(
    paths: DaemonPaths | None = None,
    *,
    timeout: float = SPAWN_TIMEOUT_SECONDS,
    allow_restart: bool = True,
) -> DaemonHandle:
    """Discover or spawn the daemon, consuming at most one restart attempt."""
    paths = paths or DaemonPaths.default()
    restart_available = allow_restart
    for _ in range(2):
        endpoint = find_daemon(paths) or _spawn_and_wait(paths, timeout)
        status = _fetch_status(endpoint)
        action = _decide_action(status, allow_restart=restart_available)
        if action != "restart":
            return _build_handle(endpoint, status, action)
        restart_available = False
        restart_daemon(endpoint, status["pid"], timeout=timeout, paths=paths)
    raise DaemonUnavailable("Yoke daemon discovery exceeded its step limit")


def _check_database(status: DaemonStatus) -> None:
    database_path = status.get("databasePath")
    if database_path is None:
        return
    requested = default_database_path().resolve()
    actual = Path(database_path).expanduser().resolve()
    if requested != actual:
        raise DaemonUnavailable(
            f"Yoke database mismatch: client requested {requested}, but the "
            f"running daemon uses {actual}. Use the daemon database path or "
            "stop it explicitly before starting with another YOKE_DB_PATH."
        )


def restart_daemon(
    socket_path: Endpoint, pid: int, *, timeout: float, paths: DaemonPaths | None = None
) -> bool:
    """Wait for a requested restart; return False if work delays shutdown."""
    with unix_client(socket_path) as client:
        response = client.post("daemon/restart", json={})
        if response.status_code == 409:
            return False
        _data(response)
    try:
        wait_for_exit(socket_path, pid, timeout=timeout, paths=paths)
    except DaemonUnavailable:
        return False
    return True


def wait_for_exit(
    socket_path: Endpoint, pid: int, *, timeout: float, paths: DaemonPaths | None = None
) -> None:
    """Wait for the lifetime lock, not just an unavailable HTTP listener."""
    paths = paths or DaemonPaths.default()
    transport = transport_for(socket_path)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        endpoint = transport.refresh_endpoint(paths, find_daemon)
        current_pid = _daemon_pid(endpoint)
        if not daemon_alive(paths) or (current_pid is not None and current_pid != pid):
            return
        time.sleep(0.05)
    raise DaemonUnavailable(f"Yoke daemon {pid} did not exit within {timeout:.0f}s")


def _spawn_and_wait(paths: DaemonPaths, timeout: float) -> Endpoint:
    started_ns = time.time_ns()
    try:
        process = spawn_daemon(paths)
    except OSError as exc:
        raise DaemonUnavailable(f"Could not start Yoke daemon: {exc}") from exc
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = find_daemon(paths)
        if found is not None:
            return found
        if process.poll() is not None and (
            error := startup_error(paths.log, since_ns=started_ns)
        ):
            raise DaemonUnavailable(error)
        time.sleep(0.05)
    if error := startup_error(paths.log, since_ns=started_ns):
        raise DaemonUnavailable(error)
    raise DaemonUnavailable(
        f"Yoke daemon did not start within {timeout:.0f}s; see {paths.log}"
    )


def _verified_tcp(endpoint: TcpEndpoint) -> bool:
    """Challenge the listener without disclosing our bearer capability first."""
    nonce = secrets.token_hex(32)
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{endpoint.port}/api/v1/",
            timeout=2.0,
            trust_env=False,
        ) as client:
            response = client.get("daemon/identity", params={"nonce": nonce})
            proof = _data(response)["proof"]
        return isinstance(proof, str) and secrets.compare_digest(
            proof, identity_proof(endpoint.token, nonce, endpoint.port)
        )
    except (httpx.HTTPError, DaemonUnavailable, KeyError, ValueError, TypeError):
        return False


def _healthy(socket_path: Endpoint) -> bool:
    transport = transport_for(socket_path)
    if not transport.exists():
        return False
    try:
        with unix_client(socket_path, timeout=2.0) as client:
            response = client.get(transport.health_path)
    except httpx.HTTPError:
        return False
    return response.status_code == 200


def _daemon_pid(socket_path: Endpoint) -> int | None:
    try:
        with unix_client(socket_path, timeout=1.0) as client:
            status = cast(DaemonStatus, _data(client.get("daemon")))
            return int(status["pid"])
    except (httpx.HTTPError, DaemonUnavailable, KeyError, ValueError):
        return None


def _data(response: httpx.Response) -> JsonObject:
    if response.is_error:
        raise DaemonUnavailable(
            f"Yoke daemon answered {response.status_code}: {response.text[:200]}"
        )
    return response.json()["data"]
