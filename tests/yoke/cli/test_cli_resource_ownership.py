from __future__ import annotations

from pathlib import Path
from typing import cast, override

import pytest

from yoke.agent.loop.agent import RuntimeAgent
from yoke.agent.models import Message
from yoke.agent.tools import LocalTool
from yoke.agent.tools.base import Closeable
from yoke.ai.providers.base import ProviderDefaults
from yoke.cli.config import runtime as config_runtime


class TrackingProvider(ProviderDefaults):
    supports_image_inputs = False
    max_images_per_message = None

    def __init__(self, *, close_error: BaseException | None = None) -> None:
        self.close_calls = 0
        self.close_error = close_error

    def complete(
        self,
        messages: list[Message],
        tools: list[dict[str, object]],
    ) -> Message:
        del messages, tools
        return Message.assistant("done")

    @override
    def close(self) -> None:
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error


class ResourceTool(LocalTool):
    name = "resource"
    description = "Own one close-tracking resource."

    @override
    def execute(self) -> dict[str, object]:
        return {"ok": True}

    @override
    def owned_resources(self) -> tuple[Closeable, ...]:
        return (cast(Closeable, self._context["resource"]),)


class TrackingResource:
    def __init__(self, *, close_error: BaseException | None = None) -> None:
        self.close_calls = 0
        self.close_error = close_error

    def close(self) -> None:
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error


def runtime_with_resource(
    tmp_path: Path,
    provider: TrackingProvider,
    resource: TrackingResource,
) -> RuntimeAgent:
    return RuntimeAgent(
        provider=provider,
        tools=[ResourceTool.bind(resource=resource)],
        tool_root=tmp_path,
    )


def test_cli_construction_failure_closes_provider_and_keeps_original_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = TrackingProvider(close_error=RuntimeError("provider close failed"))
    original_error = ValueError("config failed")
    monkeypatch.setattr(config_runtime, "prepare_provider_args", lambda _args: None)
    monkeypatch.setattr(config_runtime, "_load_cli_skill_registry", lambda _root: None)
    monkeypatch.setattr(
        config_runtime,
        "build_provider_from_args",
        lambda _args: provider,
    )

    def fail_resolution(**_kwargs: object) -> None:
        raise original_error

    monkeypatch.setattr(config_runtime, "_resolve_cli_agent_config", fail_resolution)

    with pytest.raises(ValueError) as raised:
        config_runtime.build_cli_agent_from_args(
            config_runtime.CLIArgs(root=str(tmp_path))
        )

    assert raised.value is original_error
    assert provider.close_calls == 1


def test_daemon_owned_runtime_closes_tools_then_current_provider(tmp_path, monkeypatch):
    from io import StringIO

    from tests.yoke.daemon.support import eventually
    from yoke.cli.backend.headless import run_headless_prompt

    from .terminal_daemon_support import terminal_daemon

    closed = []

    class Provider(TrackingProvider):
        @override
        def close(self):
            closed.append("provider")
            super().close()

    class Resource(TrackingResource):
        @override
        def close(self):
            closed.append("tool")
            super().close()

    first_provider, current_provider = TrackingProvider(), Provider()
    resource = Resource()
    runtime = runtime_with_resource(tmp_path, first_provider, resource)
    first_provider.close()
    runtime.provider = current_provider
    with terminal_daemon(monkeypatch, lambda _record: runtime) as terminal:
        backend = terminal.backend("owned-resource", root=tmp_path)
        backend.title("Resource fixture", [])
        assert (
            run_headless_prompt(
                backend.connection,
                "own these resources",
                stdout=StringIO(),
                stderr=StringIO(),
            )
            == 0
        )
        backend.connection.close()
        assert current_provider.close_calls == 0
    eventually(lambda: current_provider.close_calls == 1)
    assert runtime.closed
    assert resource.close_calls == 1
    assert first_provider.close_calls == 1
    assert closed == ["tool", "provider"]
