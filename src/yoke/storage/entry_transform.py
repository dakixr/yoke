"""Storage-only normalization of provider usage and existing image carriers."""

from __future__ import annotations

import base64
import json
import subprocess
import time
from dataclasses import dataclass, field

from yoke._json import is_json_dict, is_json_list
from yoke.storage.image_worker import reencode_image


class CompactionDeferred(Exception):
    """The idle budget expired; the original blob remains eligible and intact."""


def strip_usage_raw(value: object) -> None:
    """Drop raw usage on messages, including retained handoff messages."""
    if is_json_list(value):
        for item in value:
            strip_usage_raw(item)
    elif is_json_dict(value):
        if value.get("role") in {"assistant", "user", "tool", "system"}:
            usage = value.get("usage")
            if is_json_dict(usage):
                usage.pop("raw", None)
        for child in value.values():
            strip_usage_raw(child)


@dataclass
class ImageTransform:
    """Track approved image changes and leave unsupported data inline."""

    reencoded: int = 0
    failures: int = 0
    failed_urls: set[str] = field(default_factory=set)
    deadline: float | None = None

    def apply(self, value: object) -> None:
        """Visit only image_url and local_image carriers, including metadata."""
        if is_json_list(value):
            for item in value:
                self.apply(item)
        elif is_json_dict(value):
            image_url = value.get("image_url")
            if value.get("type") == "image_url" and is_json_dict(image_url):
                self._replace(image_url, "url")
            elif value.get("type") == "local_image":
                self._replace(value, "data_url")
            for child in value.values():
                self.apply(child)

    def _replace(self, carrier: dict[str, object], key: str) -> None:
        url = carrier.get(key)
        if not isinstance(url, str) or not url.startswith("data:"):
            return

        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise CompactionDeferred
        prefix, separator, payload = url.partition(",")
        if not separator or not prefix.endswith(";base64"):
            self.failures += 1
            self.failed_urls.add(url)
            return
        try:
            raw = base64.b64decode(payload, validate=True)
            if base64.b64encode(raw).decode("ascii") != payload:
                self.failures += 1
                self.failed_urls.add(url)
                return
            if self.deadline is None:
                candidate = reencode_image(raw)
            else:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise CompactionDeferred
                try:
                    candidate = reencode_image(raw, timeout=remaining)
                except subprocess.TimeoutExpired as exc:
                    raise CompactionDeferred from exc
        except CompactionDeferred:
            raise
        except Exception:  # noqa: BLE001 - an undecodable image stays inline and is counted
            self.failures += 1
            self.failed_urls.add(url)
            return
        # Preserve unusual but valid MIME prefixes if the bytes did not change.
        if candidate.partition(",")[2] != payload:
            carrier[key] = candidate
            self.reencoded += 1


def transform_entry(
    raw: bytes, *, deadline: float | None = None
) -> tuple[bytes, ImageTransform]:
    """Normalize a legacy JSON blob without materializing new model defaults."""
    value = json.loads(raw)
    strip_usage_raw(value)
    images = ImageTransform(deadline=deadline)
    images.apply(value)
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode(), images
