"""Configuration for the Yoke MCP server."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

MIN_REMOTE_WAIT_CAP_MS = 5_000
MAX_SAFE_REMOTE_WAIT_MS = 240_000


@dataclass(frozen=True, slots=True)
class MCPServerConfig:
    """Validated runtime settings for one MCP application process."""

    root: Path
    host: str = "127.0.0.1"
    port: int = 8765
    default_yield_ms: int = 30_000
    python_timeout: int = 180
    max_output_tokens: int = 20_000
    max_concurrent_calls: int = 16
    max_concurrent_process_starts: int = 8
    max_request_body_size: int = 4 * 1024 * 1024
    max_remote_wait_ms: int = MAX_SAFE_REMOTE_WAIT_MS
    allowed_hosts: tuple[str, ...] = ()
    skill_dirs: tuple[Path, ...] = ()
    bearer_token: str | None = None
    oauth_issuer_url: str | None = None
    oauth_authorization_password: str | None = None
    oauth_state_file: Path | None = None
    oauth_allowed_redirect_hosts: tuple[str, ...] = ("chatgpt.com",)
    legacy_result_text: bool = False
    json_response: bool = False
    wrappers_file: Path | None = None
    log_level: str = "info"

    def __post_init__(self) -> None:
        self._validate_paths()
        self._validate_oauth()
        self._validate_limits()

    def _validate_paths(self) -> None:
        root = self.root.expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"MCP root is not a directory: {root}")
        object.__setattr__(self, "root", root)
        resolved_skill_dirs: list[Path] = []
        for skill_dir in self.skill_dirs:
            resolved = skill_dir.expanduser().resolve()
            if not resolved.is_dir():
                raise ValueError(f"MCP skill directory is not a directory: {resolved}")
            resolved_skill_dirs.append(resolved)
        object.__setattr__(self, "skill_dirs", tuple(resolved_skill_dirs))

    def _validate_oauth(self) -> None:
        if bool(self.oauth_issuer_url) != bool(self.oauth_authorization_password):
            raise ValueError(
                "oauth_issuer_url and oauth_authorization_password must be configured together"
            )
        if not self.oauth_issuer_url:
            return
        issuer = self.oauth_issuer_url.rstrip("/")
        if not issuer.startswith(("https://", "http://localhost")):
            raise ValueError("oauth_issuer_url must use HTTPS")
        object.__setattr__(self, "oauth_issuer_url", issuer)
        state_file = self.oauth_state_file or Path("~/.local/state/yoke-mcp/oauth.json")
        object.__setattr__(self, "oauth_state_file", state_file.expanduser().resolve())

    def _validate_limits(self) -> None:
        positive = {
            "port": self.port,
            "default_yield_ms": self.default_yield_ms,
            "python_timeout": self.python_timeout,
            "max_output_tokens": self.max_output_tokens,
            "max_concurrent_calls": self.max_concurrent_calls,
            "max_concurrent_process_starts": self.max_concurrent_process_starts,
            "max_request_body_size": self.max_request_body_size,
            "max_remote_wait_ms": self.max_remote_wait_ms,
        }
        for name, value in positive.items():
            if int(value) < 1:
                raise ValueError(f"{name} must be at least 1")
        if self.max_remote_wait_ms < MIN_REMOTE_WAIT_CAP_MS:
            raise ValueError(
                f"max_remote_wait_ms must be at least {MIN_REMOTE_WAIT_CAP_MS}"
            )
        if self.max_remote_wait_ms > MAX_SAFE_REMOTE_WAIT_MS:
            raise ValueError(
                f"max_remote_wait_ms must not exceed {MAX_SAFE_REMOTE_WAIT_MS}"
            )

    @property
    def transport_allowed_hosts(self) -> list[str]:
        """Return explicit Host-header values accepted by the MCP transport."""
        defaults = [
            "127.0.0.1",
            "127.0.0.1:*",
            "localhost",
            "localhost:*",
            "[::1]",
            "[::1]:*",
        ]
        return list(dict.fromkeys([*defaults, *self.allowed_hosts]))

    def command_environment(self) -> dict[str, str]:
        """Return the service environment without Yoke MCP control variables."""
        return {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("YOKE_MCP_")
        }


def load_login_shell_environment() -> None:
    """Merge the user's login-shell environment into the MCP service process."""
    if os.name != "posix":
        return
    shell = os.environ.get("SHELL") or "/bin/sh"
    marker = b"__YOKE_LOGIN_ENV_START__\0"
    try:
        completed = subprocess.run(
            [shell, "-lc", "printf '__YOKE_LOGIN_ENV_START__\\0'; env -0"],
            check=False,
            capture_output=True,
        )
    except OSError:
        return
    if completed.returncode != 0:
        return
    _, separator, payload = completed.stdout.partition(marker)
    if not separator:
        return
    for entry in payload.split(b"\0"):
        _apply_env_entry(entry)


def _apply_env_entry(entry: bytes) -> None:
    if b"=" not in entry:
        return
    raw_key, raw_value = entry.split(b"=", 1)
    try:
        key = raw_key.decode()
        value = raw_value.decode()
    except UnicodeDecodeError:
        return
    if key and not key.startswith("YOKE_MCP_"):
        os.environ[key] = value


def env_int(name: str, default: int) -> int:
    """Read an integer environment value."""
    value = os.environ.get(name)
    return default if value is None else int(value)


def env_bool(name: str, default: bool) -> bool:
    """Read a boolean environment value."""
    value = os.environ.get(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean value")


def env_hosts(name: str = "YOKE_MCP_ALLOWED_HOSTS") -> tuple[str, ...]:
    """Read comma-separated transport Host-header patterns."""
    return tuple(
        item.strip() for item in os.environ.get(name, "").split(",") if item.strip()
    )


def env_paths(name: str) -> tuple[Path, ...]:
    """Read platform-separated filesystem paths from an environment variable."""
    value = os.environ.get(name, "")
    return tuple(Path(item) for item in value.split(os.pathsep) if item.strip())
