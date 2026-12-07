from __future__ import annotations

from pathlib import Path
from typing import override

import pytest

from yoke.agent.models import Message
from yoke.cli.bootstrap.config import resolve_agent_config

from .support import StaticProvider


def test_default_builtin_policy_uses_curated_allowlist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "yoke.agent.capabilities.builtins.find_search_binary",
        lambda name: f"/test-bin/{name}" if name in {"rg", "fd"} else None,
    )
    resolved = resolve_agent_config(
        root=tmp_path,
        base_system_prompt=None,
        include_global_tools=False,
        home=tmp_path,
    )

    active_names = {entry.tool.name for entry in resolved.tool_report.active_tools}
    denied_names = {entry.tool.name for entry in resolved.tool_report.denied_tools}

    assert active_names == {
        "attach_image",
        "edit",
        "extract_file_context",
        "fd",
        "read",
        "rg",
        "web_fetch",
        "web_research",
        "web_search",
        "write",
    }
    assert "apply_patch" not in active_names
    assert "command_exec" in denied_names
    assert "python_exec" in denied_names
    assert {"process_input", "process_read", "process_cancel"} <= denied_names
    assert resolved.tool_system_messages == []


def test_shell_capability_controls_shell_and_python_tools(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / ".yoke"
    config_dir.mkdir(parents=True)
    (config_dir / "config.json").write_text(
        '{"capabilities": {"shell": "allow"}}\n',
        encoding="utf-8",
    )

    resolved = resolve_agent_config(
        root=tmp_path,
        base_system_prompt=None,
        include_global_tools=False,
    )

    active_by_name = {
        entry.tool.name: entry.capability_id
        for entry in resolved.tool_report.active_tools
    }
    assert active_by_name["command_exec"] == "shell"
    assert active_by_name["python_exec"] == "shell"
    assert active_by_name["process_input"] == "shell"
    assert active_by_name["process_read"] == "shell"
    assert active_by_name["process_cancel"] == "shell"
    assert (
        not {"write_stdin", "process_io", "exec_command", "exec_python"}
        & active_by_name.keys()
    )


def test_gpt_models_use_apply_patch_for_file_write(tmp_path: Path) -> None:
    class Config:
        model = "gpt-5.6-sol"

    class GptProvider(StaticProvider):
        provider_name = "test"
        config = Config()

        @override
        def current_model_id(self) -> str:
            return self.config.model

    resolved = resolve_agent_config(
        root=tmp_path,
        base_system_prompt=None,
        include_global_tools=False,
        provider=GptProvider(Message.assistant("done")),
    )

    active_names = {entry.tool.name for entry in resolved.tool_report.active_tools}
    assert "apply_patch" in active_names
    assert "edit" not in active_names
    assert "write" not in active_names
    assert resolved.tool_system_messages
    instructions = resolved.tool_system_messages[0].text_content() or ""
    assert "*** Begin Patch" in instructions
