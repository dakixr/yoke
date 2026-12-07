"""`yoke db`: inspect, back up and import into the Yoke database."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

if TYPE_CHECKING:
    from yoke.session import SessionStore

db_app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Inspect, back up, and import into the Yoke session database.",
)


def _store(*, migrate: bool = False) -> SessionStore:
    from yoke.session import SessionStore
    from yoke.storage.database import DatabaseError

    try:
        return SessionStore(migrate=migrate)
    except (DatabaseError, OSError, sqlite3.Error) as exc:
        from yoke.session.repository.utils import default_database_path
        from yoke.storage.errors import database_open_error

        typer.echo(database_open_error(default_database_path(), exc), err=True)
        raise typer.Exit(1) from exc


@db_app.command("migrate")
def migrate() -> None:
    """Create or upgrade the database while the per-user daemon is stopped."""
    from yoke.daemon.instance import InstanceLock
    from yoke.daemon.paths import DaemonPaths

    # Hold the same public lifetime lock through the upgrade. A liveness probe
    # alone would race a daemon starting immediately after the check.
    lock = InstanceLock.acquire(DaemonPaths.default(), wait_seconds=0)
    if lock is None:
        typer.echo(
            "Stop the running Yoke daemon before running yoke db migrate.", err=True
        )
        raise typer.Exit(1)
    try:
        store = _store(migrate=True)
        typer.echo(f"Database migrated: {store.database_path}")
    finally:
        lock.release()


@db_app.command("check")
def check() -> None:
    """Check SQLite integrity, foreign keys, sample codecs and orphan references."""
    from yoke.session.repository.utils import default_database_path
    from yoke.storage.check import check_database

    result = check_database(default_database_path())
    for line in result.lines:
        typer.echo(line)
    if not result.ok:
        raise typer.Exit(1)


@db_app.command("info")
def info() -> None:
    """Print the database path, schema version, sizes and row counts."""
    from yoke.storage.admin import database_info

    for line in database_info(_store().database).lines():
        typer.echo(line)


@db_app.command("backup")
def backup(
    path: Annotated[Path, typer.Argument(help="New file to write the copy to.")],
) -> None:
    """Write a compact, consistent copy of the database (VACUUM INTO)."""
    from yoke.storage.admin import backup_database

    try:
        target = backup_database(_store().database, path)
    except FileExistsError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"Backed up to {target}")


@db_app.command("import-legacy")
def import_legacy(
    session_id: Annotated[
        str | None,
        typer.Argument(help="Session id to import. Omit with --all."),
    ] = None,
    all_sessions: Annotated[
        bool, typer.Option("--all", help="Import every session in the directory.")
    ] = False,
    source: Annotated[
        Path | None,
        typer.Option(
            "--from",
            help="Legacy JSONL session directory (default: ~/.yoke/sessions).",
        ),
    ] = None,
) -> None:
    """Import JSONL sessions from before the SQLite store, verifying each one.

    Safe to rerun: sessions already in the database are skipped.
    """
    from yoke.session.legacy.importer import import_legacy_sessions

    if (session_id is None) == (not all_sessions):
        typer.echo("Error: pass a SESSION_ID or --all (not both).", err=True)
        raise typer.Exit(2)
    directory = (source or Path.home() / ".yoke" / "sessions").expanduser()
    if not directory.is_dir():
        typer.echo(f"Error: {directory} is not a directory.", err=True)
        raise typer.Exit(2)
    store = _store()
    counts = {"imported": 0, "skipped": 0, "mismatch": 0, "failed": 0}
    started = time.monotonic()
    ids = None if all_sessions else [session_id or ""]
    for result in import_legacy_sessions(store, directory, ids):
        counts[result.status] += 1
        if result.status in {"mismatch", "failed"}:
            typer.echo(
                f"{result.status}: {result.session_id}: {result.detail}", err=True
            )
        elif not all_sessions:
            typer.echo(
                f"{result.status}: {result.session_id} ({result.entries} entries)"
            )
    elapsed = time.monotonic() - started
    typer.echo(
        "Imported {imported}, skipped {skipped}, mismatched {mismatch}, "
        "failed {failed}".format(**counts)
        + f" in {elapsed:.1f}s into {store.database_path}"
    )
    if counts["mismatch"] or counts["failed"]:
        raise typer.Exit(1)


@db_app.command("stats")
def stats() -> None:
    """Show physical table sizes and logical entry field sizes."""
    from yoke.storage.statistics import database_stats

    for line in database_stats(_store().database):
        typer.echo(line)


@db_app.command("compact")
def compact() -> None:
    """Compact quiet sessions to completion, collect garbage, then VACUUM."""
    from dataclasses import asdict

    from yoke.storage.admin import database_info
    from yoke.storage.compactor import compact_database

    database = _store().database
    before = database_info(database)
    typer.echo(
        f"Before: {before.file_bytes} database bytes, {before.wal_bytes} WAL bytes"
    )
    result = compact_database(database)
    for name, count in asdict(result).items():
        typer.echo(f"{name}: {count}")
    after = database_info(database)
    typer.echo(f"After: {after.file_bytes} database bytes, {after.wal_bytes} WAL bytes")
    typer.echo(
        "Active sessions and sessions with activity in the last 10 minutes were skipped."
    )
