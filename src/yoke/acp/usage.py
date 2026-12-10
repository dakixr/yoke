"""Per-prompt token usage reported to ACP clients."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from acp import schema as s

from yoke._json import is_mapping


def _count(usage: Mapping[str, object], key: str) -> int:
    value = usage.get(key)
    return value if type(value) is int and value >= 0 else 0


@dataclass(slots=True)
class TurnUsage:
    """Sum the provider-reported usage of every model response in one prompt."""

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    thought_tokens: int = 0
    cached_read_tokens: int = 0
    cached_write_tokens: int = 0
    responses: int = 0

    def add_model_end(self, data: Mapping[str, object]) -> None:
        """Add one ``session.model.ended`` payload; responses without usage are skipped."""
        usage = data.get("usage")
        if not is_mapping(usage) or type(usage.get("input_tokens")) is not int:
            return
        input_tokens = _count(usage, "input_tokens")
        output_tokens = _count(usage, "output_tokens")
        self.responses += 1
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.total_tokens += _count(usage, "total_tokens") or (
            input_tokens + output_tokens
        )
        self.thought_tokens += _count(usage, "reasoning_tokens")
        self.cached_read_tokens += _count(usage, "cached_input_tokens")
        self.cached_write_tokens += _count(usage, "cache_creation_input_tokens")

    def acp(self) -> s.Usage | None:
        """Return the ACP usage block, or ``None`` when no response reported usage."""
        if not self.responses:
            return None
        return s.Usage(
            total_tokens=self.total_tokens,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            thought_tokens=self.thought_tokens or None,
            cached_read_tokens=self.cached_read_tokens or None,
            cached_write_tokens=self.cached_write_tokens or None,
        )
