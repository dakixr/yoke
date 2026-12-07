"""Actionable storage diagnostics shared by daemon startup and CLI commands."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from yoke.storage.schema import SchemaTooNewError, SchemaTooOldError


def database_open_error(path: Path, cause: BaseException) -> str:
    """Name the database, cause and recovery action without a traceback."""
    detail = str(cause).rstrip(".")
    prefix = f"Yoke database startup failed: {path}: {detail}."
    if isinstance(cause, SchemaTooOldError):
        return prefix
    if isinstance(cause, SchemaTooNewError):
        return prefix + " Upgrade Yoke to match the database schema."
    if isinstance(cause, sqlite3.Error) and _sqlite_error_code(cause) in {
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    }:
        return prefix + " Close other database writers, then retry. Run yoke db check."
    return (
        prefix + " Run yoke db check. If damaged, stop Yoke clients and restore "
        "the latest adjacent yoke.db.pre-v<N> backup before starting again."
    )


def _sqlite_error_code(error: sqlite3.Error) -> int | None:
    try:
        return error.sqlite_errorcode
    except AttributeError:  # Only errors SQLite itself raised carry a code.
        return None
