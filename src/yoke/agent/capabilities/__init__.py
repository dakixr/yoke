"""Provider-aware capability registry for yoke agents."""

from yoke.agent.capabilities.base import BaseCapability, CapabilityRegistration
from yoke.agent.capabilities.builtins import (
    FileWriteCapability,
    ToolClassCapability,
    bind_tool_class,
    builtin_capabilities,
    create_builtin_capabilities,
    create_builtin_tool_entries,
    known_builtin_capability_ids,
    model_prefers_apply_patch,
    resolve_builtin_capability,
)

__all__ = [
    "BaseCapability",
    "CapabilityRegistration",
    "FileWriteCapability",
    "ToolClassCapability",
    "bind_tool_class",
    "builtin_capabilities",
    "create_builtin_capabilities",
    "create_builtin_tool_entries",
    "known_builtin_capability_ids",
    "model_prefers_apply_patch",
    "resolve_builtin_capability",
]
