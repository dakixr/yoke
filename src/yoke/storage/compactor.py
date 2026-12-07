"""Resumable storage compaction with image work outside short transactions."""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass

from yoke.storage.blob_codec import (
    EncodedBlob,
    collect_blobs,
    decode_blob,
    prepare_blob,
)
from yoke.storage.database import Database
from yoke.storage.entry_transform import (
    CompactionDeferred,
    ImageTransform,
    transform_entry,
)

LOGGER = logging.getLogger(__name__)

# Shared entry hashes are only rewritten when *all* owners are quiet. Admission
# settlement is authoritative even for turns older than the activity window.
_BUSY = """
   julianday(coalesce(s.updated_at, s.created_at, 'now')) > julianday('now', '-10 minutes')
   OR julianday(s.last_user_at) > julianday('now', '-10 minutes')
   OR EXISTS (SELECT 1 FROM events ev WHERE ev.session_id = s.id
              AND julianday(ev.time) > julianday('now', '-10 minutes'))
   OR EXISTS (SELECT 1 FROM inputs i WHERE i.session_id = s.id
              AND (i.phase IN ('promoted', 'running')
                   OR (i.phase IS NULL AND json_extract(i.admission, '$.state') = 'promoted'
                       AND coalesce(json_extract(i.admission, '$.settled'), 0) = 0)))
   OR EXISTS (SELECT 1 FROM events started WHERE started.session_id = s.id
              AND started.type = 'session.compaction.started'
              AND NOT EXISTS (SELECT 1 FROM events terminal
                  WHERE terminal.session_id = s.id AND terminal.seq > started.seq
                  AND terminal.type IN ('session.compaction.ended', 'session.compaction.failed')
                  AND json_extract(terminal.data, '$.operationID') IS
                      json_extract(started.data, '$.operationID')))

"""
_QUIET = (
    """
NOT EXISTS (
 SELECT 1 FROM entries owner JOIN sessions s ON s.id = owner.session_id
 WHERE (owner.message_sha256 = b.sha256 OR owner.metadata_sha256 = b.sha256)
 AND ("""
    + _BUSY
    + "))"
)
_METADATA = (
    """
SELECT e.session_id, e.seq, e.metadata FROM entries e JOIN sessions s ON s.id = e.session_id
WHERE e.metadata IS NOT NULL AND NOT coalesce(("""
    + _BUSY
    + "), 0)"
)
_ELIGIBLE = (
    """
FROM blobs b
WHERE NOT EXISTS (SELECT 1 FROM blob_compaction c WHERE c.sha256 = b.sha256)
AND (EXISTS (SELECT 1 FROM entries WHERE message_sha256 = b.sha256)
     OR EXISTS (SELECT 1 FROM entries WHERE metadata_sha256 = b.sha256))
AND """
    + _QUIET
)
_CANDIDATES = "SELECT b.sha256, b.data " + _ELIGIBLE


@dataclass
class CompactionResult:
    """Counts from committed batches, safe to add across resumptions."""

    processed: int = 0
    entries_rewritten: int = 0
    images_externalized: int = 0
    images_reencoded: int = 0
    failures_inline: int = 0
    metadata_rewritten: int = 0

    def add(self, other: CompactionResult) -> None:
        """Accumulate a completed batch."""
        self.processed += other.processed
        self.entries_rewritten += other.entries_rewritten
        self.images_externalized += other.images_externalized
        self.images_reencoded += other.images_reencoded
        self.failures_inline += other.failures_inline
        self.metadata_rewritten += other.metadata_rewritten


def compact_batch(
    database: Database, *, limit: int = 2, nonblocking: bool = False
) -> CompactionResult:
    """Prepare bounded work, then recheck quietness in each write transaction.

    A competing writer wins over idle maintenance. Each entry's transform is
    committed atomically with references, session counters and cache revisions.
    """
    result = CompactionResult()
    started = time.monotonic()
    with database.read() as connection:
        candidates = connection.execute(_CANDIDATES + " LIMIT ?", (limit,)).fetchall()
    for old_sha, stored in candidates:
        if nonblocking and time.monotonic() - started > 0.2:
            break
        original_size = 0
        try:
            with database.read() as connection:
                raw = decode_blob(connection, old_sha, stored)
            if raw is None:
                raise ValueError(f"Missing entry blob: {old_sha}")
            original_size = len(raw)
            transformed, images = (
                transform_entry(raw, deadline=started + 0.2)
                if nonblocking
                else transform_entry(raw)
            )
            prepared = prepare_blob(transformed, inline_urls=images.failed_urls)
        except CompactionDeferred:
            # Budget exhaustion is not corruption. Explicit compaction has no
            # idle deadline and can finish entries too large for maintenance.
            return result
        except Exception:  # noqa: BLE001 - a failed blob stays inline
            LOGGER.debug(
                "Leaving failed compaction blob %s inline", old_sha, exc_info=True
            )
            images = ImageTransform(failures=1)
            prepared = None
        try:
            with (
                database.write_nowait()
                if nonblocking
                else database.write() as connection
            ):
                eligible = connection.execute(
                    "SELECT 1 " + _ELIGIBLE + " AND b.sha256 = ?", (old_sha,)
                ).fetchone()
                if eligible is None:
                    continue
                if prepared is None:
                    # Preserve the original codec and bytes, including damaged
                    # evidence. Completion and failure markers commit together.
                    connection.execute(
                        "INSERT OR IGNORE INTO blob_compaction VALUES (?)", (old_sha,)
                    )
                    connection.execute(
                        "INSERT OR REPLACE INTO blob_compaction_failures VALUES (?, 1)",
                        (old_sha,),
                    )
                    result.processed += 1
                    result.failures_inline += 1
                    continue
                new_sha, rewritten = _replace_blob(
                    connection, old_sha, prepared, original_size
                )
                result.processed += 1
                result.entries_rewritten += rewritten
                externalized = (
                    len(prepared.refs)
                    if connection.execute(
                        "SELECT 1 FROM blob_codecs WHERE sha256 = ?", (new_sha,)
                    ).fetchone()
                    else 0
                )
                result.images_externalized += externalized
                result.images_reencoded += images.reencoded
                failures = (
                    images.failures
                    + prepared.failures
                    + len(prepared.refs)
                    - externalized
                )
                if failures:
                    connection.execute(
                        "INSERT OR REPLACE INTO blob_compaction_failures VALUES (?, ?)",
                        (new_sha, failures),
                    )
                result.failures_inline += failures
        except sqlite3.OperationalError as exc:
            if not nonblocking or exc.sqlite_errorcode not in {
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            }:
                raise
            break
    # Legacy whole-metadata replacements are independent blobs, with their own
    # reachability roots. Do not merge them into shared entry blobs.
    if result.processed < limit:
        result.metadata_rewritten = _convert_metadata(
            database, limit - result.processed, nonblocking
        )
    return result


def _replace_blob(
    connection: sqlite3.Connection,
    old_sha: str,
    prepared: EncodedBlob,
    original_size: int,
) -> tuple[str, int]:
    """Point every entry at the compacted blob; return its hash and entry count.

    Owning sessions get their byte counters and revisions bumped in the same
    transaction so caches observe the rewrite.
    """
    owners = connection.execute(
        "SELECT session_id, count(*) FROM entries WHERE message_sha256 = ? GROUP BY session_id",
        (old_sha,),
    ).fetchall()
    metadata_owners = connection.execute(
        "SELECT DISTINCT session_id FROM entries WHERE metadata_sha256 = ?",
        (old_sha,),
    ).fetchall()
    new_sha = prepared.insert(connection, replace_inline=True)
    connection.execute(
        "UPDATE entries SET message_sha256 = ? WHERE message_sha256 = ?",
        (new_sha, old_sha),
    )
    connection.execute(
        "UPDATE entries SET metadata_sha256 = ? WHERE metadata_sha256 = ?",
        (new_sha, old_sha),
    )
    affected = {
        owner: count * (len(prepared.raw) - original_size) for owner, count in owners
    }
    affected.update({owner: affected.get(owner, 0) for (owner,) in metadata_owners})
    for owner, delta in affected.items():
        connection.execute(
            "UPDATE sessions SET message_bytes = message_bytes + ?, rev = rev + 1, rewrite_rev = rev + 1 WHERE id = ?",
            (delta, owner),
        )
        connection.execute(
            "UPDATE entries SET rev = (SELECT rev FROM sessions WHERE id = ?) WHERE session_id = ? AND (message_sha256 = ? OR metadata_sha256 = ?)",
            (owner, owner, new_sha, new_sha),
        )
    connection.execute("INSERT OR IGNORE INTO blob_compaction VALUES (?)", (new_sha,))
    return new_sha, sum(count for _, count in owners)


def _convert_metadata(database: Database, limit: int, nonblocking: bool) -> int:
    with database.read() as connection:
        rows = connection.execute(_METADATA + " LIMIT ?", (limit,)).fetchall()
    count = 0
    for owner, seq, metadata in rows:
        # Stage only. The next pass transforms the blob after the same quiet
        # checks as entry blobs, including recent durable events.
        prepared = prepare_blob(metadata.encode())
        try:
            with (
                database.write_nowait()
                if nonblocking
                else database.write() as connection
            ):
                current = connection.execute(
                    _METADATA + " AND e.session_id = ? AND e.seq = ?",
                    (owner, seq),
                ).fetchone()
                if current != (owner, seq, metadata):
                    continue
                digest = prepared.insert(connection)
                connection.execute(
                    "UPDATE entries SET metadata = NULL, metadata_sha256 = ? WHERE session_id = ? AND seq = ?",
                    (digest, owner, seq),
                )
                count += 1
        except sqlite3.OperationalError as exc:
            if not nonblocking or exc.sqlite_errorcode not in {
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            }:
                raise
            break
    return count


def compact_database(database: Database) -> CompactionResult:
    """Finish eligible work, collect orphan images, and reclaim physical space."""
    total = CompactionResult()
    while True:
        batch = compact_batch(database, limit=16)
        total.add(batch)
        if not batch.processed and not batch.metadata_rewritten:
            break
    with database.write() as connection:
        while collect_blobs(connection, limit=1024):
            pass
    # VACUUM owns a separate connection; no open transaction or read snapshot.
    connection = sqlite3.connect(database.path, isolation_level=None)
    try:
        connection.execute("PRAGMA busy_timeout=5000")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("VACUUM")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()
    return total
