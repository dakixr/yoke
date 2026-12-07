"""Bounded ephemeral result retention and wire-budget batch projection."""

from __future__ import annotations

import json
import secrets
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast


def encoded_size(value: object) -> int:
    """Return the ASCII-escaped JSON wire length of a value."""
    return len(json.dumps(value, ensure_ascii=True))


def minimum_budget(ids: list[str]) -> int:
    """Reserve room for escaped item IDs, per-item receipts, and envelope."""
    return 1024 + sum(512 + encoded_size(item_id) for item_id in ids)


@dataclass(slots=True)
class Entry:
    owner: str
    encoded: str
    expires: float


class ResultStore:
    def __init__(self, *, max_bytes: int = 64 * 1024 * 1024, ttl: int = 900) -> None:
        self.max_bytes = max_bytes
        self.ttl = ttl
        self._entries: dict[str, Entry] = {}
        self._lock = threading.Lock()

    def put(self, data: object, *, owner: str = "service") -> dict[str, object]:
        encoded = json.dumps(data, ensure_ascii=True, separators=(",", ":"))
        if len(encoded) > self.max_bytes:
            raise ValueError("Result exceeds retention budget; narrow the request")
        with self._lock:
            self._prune()
            used = sum(len(entry.encoded) for entry in self._entries.values())
            if used + len(encoded) > self.max_bytes:
                raise ValueError("Result store is full; retry after results expire")
            ref = secrets.token_urlsafe(24)
            self._entries[ref] = Entry(owner, encoded, time.monotonic() + self.ttl)
        return {
            "result_ref": ref,
            "bytes": len(encoded),
            "expires_in_seconds": self.ttl,
        }

    def read(
        self,
        ref: str,
        *,
        owner: str = "service",
        cursor: int = 0,
        limit: int = 16000,
        fields: list[str] | None = None,
    ) -> dict[str, object]:
        with self._lock:
            self._prune()
            entry = self._entries.get(ref)
            if entry is None or entry.owner != owner:
                raise ValueError("Unknown or expired result handle")
            encoded = entry.encoded
        if fields:
            value = json.loads(encoded)
            if not isinstance(value, dict):
                raise ValueError("Field selection requires an object result")
            encoded = json.dumps(
                {key: value[key] for key in fields if key in value}, ensure_ascii=True
            )
        if cursor > len(encoded):
            raise ValueError("Cursor is beyond the retained result")
        end = min(len(encoded), cursor + limit)
        return {
            "ok": True,
            "result_ref": ref,
            "content": encoded[cursor:end],
            "cursor": cursor,
            "next_cursor": end if end < len(encoded) else None,
            "bytes": len(encoded),
            "complete": end == len(encoded),
        }

    def project(
        self,
        data: Mapping[str, object],
        *,
        limit: int = 16000,
        fields: list[str] | None = None,
    ) -> dict[str, object]:
        selected: dict[str, object] = (
            {key: data[key] for key in fields if key in data} if fields else dict(data)
        )
        encoded = json.dumps(selected, ensure_ascii=True)
        if len(encoded) <= limit:
            return selected
        retained = self.put(data)
        result: dict[str, object] = {
            "ok": data.get("ok", True),
            "truncated": True,
            **retained,
            "preview": "",
        }
        low, high = 0, min(len(encoded), limit)
        while low < high:
            middle = (low + high + 1) // 2
            result["preview"] = encoded[:middle]
            if len(json.dumps(result, ensure_ascii=True)) <= limit:
                low = middle
            else:
                high = middle - 1
        result["preview"] = encoded[:low]
        return result

    def _prune(self) -> None:
        now = time.monotonic()
        self._entries = {
            key: entry for key, entry in self._entries.items() if entry.expires > now
        }

    def close(self) -> None:
        with self._lock:
            self._entries.clear()


def project_batch(
    result: dict[str, object], store: ResultStore, budget: int
) -> dict[str, object]:
    """Keep per-item outcomes while reducing a batch result to its wire budget."""
    if encoded_size(result) <= budget:
        return result
    raw_items = result.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("Batch result is missing items")
    original = [cast(dict[str, object], item) for item in raw_items]
    items: list[dict[str, object]] = [
        {"id": item["id"], "status": item["status"]} for item in original
    ]
    projected: dict[str, object] = {**result, "items": items}
    remaining = budget - encoded_size(projected)
    for index, item in enumerate(original):
        allowance = remaining // (len(items) - index)
        base = items[index]
        items[index] = _project_batch_item(item, base, store, allowance)
        remaining -= encoded_size(items[index]) - encoded_size(base)
    if encoded_size(projected) > budget:
        raise ValueError("Batch result exceeds its wire budget")
    return projected


def _project_batch_item(
    item: dict[str, object],
    base: dict[str, object],
    store: ResultStore,
    allowance: int,
) -> dict[str, object]:
    if encoded_size(item) - encoded_size(base) <= allowance:
        return item
    if allowance < 256:
        raise ValueError("Batch budget cannot retain every item outcome")
    payload: dict[str, object] = {
        key: value for key, value in item.items() if key not in {"id", "status"}
    }
    if set(payload) == {"data"} and isinstance(payload["data"], dict):
        payload = cast(dict[str, object], payload["data"])
    try:
        return {**base, "data": store.project(payload, limit=allowance - 16)}
    except ValueError:
        return {
            **base,
            "status": "error",
            "error": "Result could not be retained; narrow the request",
        }
