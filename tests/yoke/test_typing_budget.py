"""Ratchet: dynamic attribute access stays at trust boundaries.

Interior code uses typed attributes. Raise a budget only for a new trust
boundary (plugin objects, untyped third-party values, PEP 562 re-exports);
lower it whenever a call goes away.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "src" / "yoke"

BUDGETS = {"getattr": 26, "hasattr": 3, "setattr": 3}


@pytest.mark.parametrize(("name", "budget"), BUDGETS.items())
def test_dynamic_attribute_budget(name: str, budget: int) -> None:
    pattern = re.compile(rf"(?<![\w.]){name}\(")
    hits = [
        f"{path.relative_to(SOURCE)}:{number}"
        for path in sorted(SOURCE.rglob("*.py"))
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if pattern.search(line)
    ]
    assert len(hits) <= budget, (
        f"{name}() calls rose to {len(hits)} (budget {budget}). Use a typed "
        "attribute, Protocol, or TypedDict instead:\n" + "\n".join(hits)
    )
