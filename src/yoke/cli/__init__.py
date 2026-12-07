from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from yoke.cli.backend.startup import run_daemon_cli as run_cli
    from yoke.cli.config import CLIArgs
    from yoke.cli.main import app, main


def __getattr__(name: str) -> object:
    """Load CLI exports only when callers request them."""
    if name == "CLIArgs":
        from yoke.cli.config import CLIArgs

        globals()[name] = CLIArgs
        return CLIArgs
    if name in {"app", "main"}:
        from yoke.cli import main as main_module

        value = getattr(main_module, name)
        globals()[name] = value
        return value
    if name == "run_cli":
        from yoke.cli.backend.startup import run_daemon_cli as run_cli

        globals()[name] = run_cli
        return run_cli
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["CLIArgs", "app", "main", "run_cli"]
