"""Local tool classes for agent tool execution."""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Protocol, Self, cast, override

from pydantic import BaseModel, ConfigDict, PrivateAttr

from yoke.agent.models import AgentContext, Message

if TYPE_CHECKING:
    from yoke.agent.tools.context import ToolRuntimeContext

DEFAULT_GLOB = "*"


class Closeable(Protocol):
    """A resource whose lifetime a tool owns."""

    def close(self) -> None: ...


class LocalTool(BaseModel, ABC):
    """Abstract base class for locally executable agent tools."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: ClassVar[str]
    description: ClassVar[str]
    is_yoke_tool: ClassVar[bool] = False
    execute_in_process: ClassVar[bool] = False
    provider_result_projection: ClassVar[str | None] = None
    preserve_cancelled_result: ClassVar[bool] = False
    """Keep a cancelled in-process result, such as a process handle or cursor."""
    _context: dict[str, object] = PrivateAttr(default_factory=dict)

    def binding_value(self, key: str) -> object | None:
        """Read tool-local execution state shared by parsed invocations."""
        return self._context.get(key)

    def bind_value(self, key: str, value: object) -> None:
        """Attach tool-local execution state for later parsed invocations."""
        self._context[key] = value

    def bindings(self) -> dict[str, object]:
        """Return a copy of every execution binding."""
        return dict(self._context)

    def replace_bindings(self, bindings: Mapping[str, object]) -> None:
        """Replace execution bindings verbatim, without subclass validation."""
        self._context = dict(bindings)

    def rebind(self, **context: object) -> Self:
        """Replace execution bindings through the subclass validation hook."""
        self._bind_context(**context)
        return self

    @classmethod
    def bind(cls, **context: object) -> LocalTool:
        """Create a bound tool instance with the given execution context."""
        return cls.model_construct().rebind(**context)

    def _bind_context(self, **context: object) -> None:
        self._context = dict(context)

    def bind_runtime_context(self, runtime_context: ToolRuntimeContext) -> None:
        """Attach provider/model runtime context metadata to this tool."""
        self._context["runtime_context"] = runtime_context
        self._context.setdefault("root", runtime_context.root)
        self._context.setdefault("home", runtime_context.home)
        self._context.setdefault("provider", runtime_context.provider)
        self._context.setdefault("model", runtime_context.model)
        self._context.setdefault("cancel_requested", runtime_context.cancel_requested)
        self._context["command_process_manager"] = (
            runtime_context.command_process_manager
        )
        self._context["seen_command_completion_events"] = (
            runtime_context.seen_command_completion_events
        )

    def _is_cancel_requested(self) -> bool:
        callback = self._context.get("cancel_requested")
        if not callable(callback):
            return False
        callback_fn = cast(Callable[[], object], callback)
        return bool(callback_fn())

    def supports_parallel_in_process(self) -> bool:
        """Return whether this parent-process tool is safe to run concurrently."""
        return False

    @property
    def context(self) -> ToolRuntimeContext:
        """Return the provider-aware runtime context bound by the agent."""
        value = self._context.get("runtime_context")
        if value is None:
            raise RuntimeError("Tool runtime context is not bound")
        return cast("ToolRuntimeContext", value)

    def to_definition(self) -> dict[str, object]:
        """Return the tool definition dict for the provider API."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.__class__.model_json_schema(by_alias=True),
            },
        }

    def parse_arguments(self, arguments: dict[str, object]) -> LocalTool:
        """Parse the given arguments dict and return a bound tool instance."""
        return self.__class__.model_validate(arguments).rebind(**self.bindings())

    @abstractmethod
    def execute(self) -> dict[str, object]:
        """Execute the tool and return the result dict."""
        raise NotImplementedError

    def apply_result(
        self,
        context: AgentContext,
        result: dict[str, object],
    ) -> None:
        """Apply any side effects of the tool result to the agent context."""
        del context, result

    def pending_context_messages(
        self,
        result: dict[str, object],
    ) -> list[Message]:
        """Return extra messages to append after the tool result, if any."""
        del result
        return []

    def owned_resources(self) -> tuple[Closeable, ...]:
        """Return closeable resources whose lifetime follows this tool."""
        return ()


class WorkspaceTool(LocalTool):
    """A tool that operates within a bounded workspace directory."""

    _root: Path = PrivateAttr()

    @override
    def _bind_context(self, **context: object) -> None:
        root = context.get("root")
        if root is None:
            raise ValueError("Workspace root is required")
        if isinstance(root, Path):
            candidate = root.resolve()
        elif isinstance(root, str):
            candidate = Path(root).resolve()
        elif isinstance(root, os.PathLike):
            resolved_root = os.fspath(root)
            if not isinstance(resolved_root, str):
                raise ValueError("Workspace root must be a string path")
            candidate = Path(resolved_root).resolve()
        else:
            raise ValueError("Workspace root must be path-like")
        if not candidate.exists() or not candidate.is_dir():
            raise ValueError(
                f"Workspace root does not exist or is not a directory: {root}"
            )
        self._context = dict(context)
        self._context["root"] = candidate
        self._root = candidate

    @property
    def root(self) -> Path:
        """Return the resolved workspace root path."""
        return self._root

    def _require_live_root(self) -> Path:
        """Reject a workspace that disappeared after tool registration."""
        root = self._root
        if not root.exists() or not root.is_dir():
            raise ValueError(
                f"Workspace root does not exist or is not a directory: {root}"
            )
        return root

    def _ensure_parent_directory(self, path: Path) -> None:
        """Create missing descendants without ever recreating the workspace root."""
        _ensure_parent_directory(path, root=self._require_live_root())

    def _resolve_path(
        self, raw_path_value: str, *, allow_missing: bool = False
    ) -> Path:
        if not raw_path_value.strip():
            raise ValueError("Path must be a non-empty path")
        root = self._require_live_root()
        raw_path = Path(raw_path_value)
        candidate = (
            raw_path.resolve()
            if raw_path.is_absolute()
            else (root / raw_path).resolve()
        )
        if not allow_missing and not candidate.exists():
            raise FileNotFoundError(raw_path_value)
        return candidate

    def _ensure_text_file(self, path: Path) -> None:
        if not path.exists():
            raise FileNotFoundError(path)
        if not path.is_file():
            raise ValueError(f"Path is not a regular file: {self._display_path(path)}")

    def _success(self, **payload: object) -> dict[str, object]:
        return {"ok": True, **payload}

    def _error(self, error: str, **payload: object) -> dict[str, object]:
        return {"ok": False, "error": error, **payload}

    def _display_path(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.root))
        except ValueError:
            return str(path)

    def _read_existing_text(self, path: Path) -> str | None:
        if not path.exists() or not path.is_file():
            return None
        try:
            return path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return None


def _ensure_parent_directory(path: Path, *, root: Path) -> None:
    """Create a target parent while treating the existing root as a hard anchor."""
    if not root.exists() or not root.is_dir():
        raise ValueError(f"Workspace root does not exist or is not a directory: {root}")
    parent = path.parent
    if parent.exists():
        return
    try:
        relative = parent.relative_to(root)
    except ValueError:
        # Absolute paths outside the workspace remain supported. They cannot
        # recreate the workspace root because their parent chain is independent.
        parent.mkdir(parents=True, exist_ok=True)
        return
    current = root
    for part in relative.parts:
        current = current / part
        # Deliberately omit parents=True. If the root disappears between the
        # check above and this mkdir, creation fails rather than recreating it.
        current.mkdir(exist_ok=True)
