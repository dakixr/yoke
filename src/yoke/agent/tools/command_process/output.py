"""Bounded output ownership for active and completed command processes."""

from __future__ import annotations

import codecs
from collections import deque
from dataclasses import dataclass
from itertools import islice

from yoke.agent.tools.command_process.types import (
    MAX_RETAINED_OUTPUT_BYTES,
    CommandProcessOutputChunk,
    CommandProcessOutputPage,
    CommandProcessSnapshot,
    decode_command_output_chunk,
)


def _legacy_byte_fallback(error: UnicodeError) -> tuple[str, int]:
    if not isinstance(error, UnicodeDecodeError):
        raise error
    return error.object[error.start : error.end].decode(
        "cp1252", errors="replace"
    ), error.end


codecs.register_error("yoke-command-text", _legacy_byte_fallback)


def command_decoder() -> codecs.IncrementalDecoder:
    """Keep split UTF-8 characters intact while accepting legacy terminal bytes."""
    return codecs.getincrementaldecoder("utf-8")(errors="yoke-command-text")


@dataclass(slots=True, frozen=True)
class _OutputRecord:
    seq: int
    raw: bytes
    suppress_leading_lf: bool

    def decoded(self, *, include_previous: bool, exact: bool = False) -> str:
        text = decode_command_output_chunk(self.raw)
        if exact:
            return text
        if include_previous and self.suppress_leading_lf and text.startswith("\n"):
            text = text[1:]
        return text.replace("\r\n", "\n").replace("\r", "\n")


class RetainedProcessOutput:
    """Own one bounded cursor/history output ring."""

    def __init__(self) -> None:
        self._retained: deque[_OutputRecord] = deque()
        self._retained_bytes = 0
        self._next_seq = 1
        self._truncated_before_seq = 0
        self._original_bytes = 0
        self._previous_ended_cr = False

    def append(self, raw: bytes) -> None:
        if not raw:
            return
        decoded = decode_command_output_chunk(raw)
        record = _OutputRecord(
            seq=self._next_seq,
            raw=raw,
            suppress_leading_lf=self._previous_ended_cr and decoded.startswith("\n"),
        )
        self._previous_ended_cr = decoded.endswith("\r")
        self._original_bytes += len(raw)
        self._next_seq += 1

        self._retained.append(record)
        self._retained_bytes += len(raw)
        while self._retained_bytes > MAX_RETAINED_OUTPUT_BYTES:
            dropped = self._retained.popleft()
            self._retained_bytes -= len(dropped.raw)
            self._truncated_before_seq = dropped.seq

    def tail(self) -> str:
        return _decode_records(tuple(self._retained), first_has_previous=False)

    def page(
        self, *, after_seq: int, limit: int, exact: bool = False
    ) -> CommandProcessOutputPage:
        records = (
            ()
            if after_seq >= self.latest_seq
            else tuple(
                islice(
                    (record for record in self._retained if record.seq > after_seq),
                    limit,
                )
            )
        )
        return CommandProcessOutputPage(
            chunks=_page_chunks(records, after_seq=after_seq, exact=exact),
            latest_seq=self.latest_seq,
            truncated_before_seq=self._truncated_before_seq,
        )

    def freeze(self) -> tuple[_OutputRecord, ...]:
        return tuple(self._retained)

    @property
    def original_bytes(self) -> int:
        return self._original_bytes

    @property
    def retained_bytes(self) -> int:
        return self._retained_bytes

    @property
    def latest_seq(self) -> int:
        return self._next_seq - 1

    @property
    def truncated_before_seq(self) -> int:
        return self._truncated_before_seq


@dataclass(slots=True, frozen=True)
class CompletedCommandProcess:
    """One final snapshot and its exact bounded output sequence history."""

    snapshot: CommandProcessSnapshot
    output_records: tuple[_OutputRecord, ...]

    def output_page(
        self, *, after_seq: int, limit: int, exact: bool = False
    ) -> CommandProcessOutputPage:
        records = (
            ()
            if after_seq >= self.snapshot.latest_output_seq
            else tuple(
                islice(
                    (
                        record
                        for record in self.output_records
                        if record.seq > after_seq
                    ),
                    limit,
                )
            )
        )
        return CommandProcessOutputPage(
            chunks=_page_chunks(records, after_seq=after_seq, exact=exact),
            latest_seq=self.snapshot.latest_output_seq,
            truncated_before_seq=self.snapshot.truncated_before_seq,
        )


def _page_chunks(
    records: tuple[_OutputRecord, ...], *, after_seq: int, exact: bool = False
) -> tuple[CommandProcessOutputChunk, ...]:
    return tuple(
        CommandProcessOutputChunk(
            seq=record.seq,
            text=record.decoded(
                include_previous=index > 0 or record.seq == after_seq + 1,
                exact=exact,
            ),
        )
        for index, record in enumerate(records)
    )


def _decode_records(
    records: tuple[_OutputRecord, ...], *, first_has_previous: bool
) -> str:
    return "".join(
        record.decoded(include_previous=index > 0 or first_has_previous)
        for index, record in enumerate(records)
    )
