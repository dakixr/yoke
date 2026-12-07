"""Cleanup for resources created while configuring or running the CLI."""

from typing import Protocol


class Closeable(Protocol):
    """Resource with explicit synchronous cleanup."""

    def close(self) -> None: ...


def close_quietly(resource: Closeable, *, suppress_errors: bool = True) -> None:
    """Close a resource, optionally preserving shutdown failures."""
    try:
        resource.close()
    except Exception:
        if not suppress_errors:
            raise
