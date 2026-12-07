"""Windows prompt-toolkit compatibility fixes."""

from __future__ import annotations

import asyncio
import sys
import weakref
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar, cast

_ExecutorResultT = TypeVar("_ExecutorResultT")

# Wrappers already installed, so a second call does not wrap them again.
_SHUTDOWN_SAFE_WRAPPERS: weakref.WeakSet[Callable[..., object]] = weakref.WeakSet()


def patch_prompt_toolkit_win32_executor_shutdown() -> None:
    """Suppress prompt-toolkit's benign Win32 input shutdown reschedule."""
    if sys.platform != "win32":
        return
    try:
        from prompt_toolkit.input import win32
    except ImportError:
        return
    original = win32.run_in_executor_with_context
    if original in _SHUTDOWN_SAFE_WRAPPERS:
        return

    def run_in_executor_shutdown_safe(
        func: Callable[..., _ExecutorResultT],
        *args: object,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> Awaitable[_ExecutorResultT] | None:
        try:
            return original(func, *args, loop=loop)
        except RuntimeError as exc:
            if str(exc) == "Executor shutdown has been called":
                return None
            raise

    _SHUTDOWN_SAFE_WRAPPERS.add(run_in_executor_shutdown_safe)
    win32.run_in_executor_with_context = cast(
        Any,
        run_in_executor_shutdown_safe,
    )
