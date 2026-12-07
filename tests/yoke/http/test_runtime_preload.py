from __future__ import annotations

import asyncio
import importlib
from threading import get_ident
from types import ModuleType

import pytest

from yoke.http.app import _warm_runtime_import


def test_http_runtime_preloads_on_background_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, int]] = []
    real_import_module = importlib.import_module
    main_thread = get_ident()

    def observe_import(name: str, package: str | None = None) -> ModuleType:
        if name == "yoke.http.runtime.runtime":
            calls.append((name, get_ident()))
        return real_import_module(name, package)

    monkeypatch.setattr(importlib, "import_module", observe_import)
    asyncio.run(_warm_runtime_import(initial_delay_seconds=0))

    assert len(calls) == 1
    assert calls[0][1] != main_thread
