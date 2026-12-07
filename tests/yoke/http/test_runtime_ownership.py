"""Loop confinement, blocking storage, and explicit session context regressions."""

from __future__ import annotations

from pathlib import Path
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tests.yoke.http.test_attachment_continuation import RecordingProvider
from yoke.agent.loop import RuntimeAgent
from yoke.agent.models import Message
from yoke.ai.providers import plugins
from yoke.ai.providers.base import ProviderModelInfo
from yoke.http.app import HttpAppSettings, create_app
from yoke.http.models.prompt import PromptAdmissionRequest
from yoke.http.runtime.turns import TurnExecution
from yoke.session.admissions import AdmissionRecord


@pytest.mark.parametrize("attached_clients", [False, True])
def test_http_session_closes_shared_plugin_backend_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attached_clients: bool
) -> None:
    class Backend:
        config = SimpleNamespace(model="model")
        closes = 0

        def complete(
            self, messages: list[Message], tools: list[dict[str, object]]
        ) -> Message:
            assert self.closes == 0
            return Message.assistant("done")

        def close(self) -> None:
            self.closes += 1

    backend = Backend()
    model = ProviderModelInfo(
        id="model", display_name="Model", context_window_tokens=100_000
    )
    registrations = [
        plugins.LoadedProviderPlugin(
            name=name,
            source_path=tmp_path / f"{name}.py",
            factory=lambda _context: backend,
            list_models=lambda _context: [model],
        )
        for name in ("alpha", "beta")
    ]
    monkeypatch.setattr(
        plugins, "load_global_provider_plugins", lambda **_: registrations
    )
    app = create_app(
        HttpAppSettings(
            auth_token="test-token", session_directory=tmp_path / "sessions"
        )
    )
    with TestClient(app, headers={"Authorization": "Bearer test-token"}) as client:
        sessions = "/api/v1/session"
        session = f"{sessions}/shared"
        created = client.post(
            sessions,
            json={
                "id": "shared",
                "title": "Shared backend",
                "location": {"directory": str(tmp_path)},
                "selection": {"provider": "alpha", "model": "model"},
            },
        )
        assert created.status_code == 200, created.text
        for index in range(2):
            payload: dict[str, object] = {
                "prompt": {"text": f"prompt {index}"},
                "resume": True,
            }
            if attached_clients:
                owner = f"client-{index}"
                attached = client.put(
                    f"{session}/client", json={"owner": owner, "mode": "full-access"}
                )
                assert attached.status_code == 200, attached.text
                payload["clientID"] = owner
            elif index:
                selected = client.post(
                    f"{session}/selection", json={"provider": "beta", "model": "model"}
                )
                assert selected.status_code == 200, selected.text
                assert selected.json()["data"]["effective"]["provider"] == "beta"
            admitted = client.post(f"{session}/prompt", json=payload)
            assert admitted.status_code == 200, admitted.text
            settled = client.post(f"{session}/wait", params={"timeoutMs": 3000})
            assert settled.status_code == 200, settled.text
            assert settled.json()["data"]["state"] == "idle", settled.text
        assert backend.closes == 0
    assert backend.closes == 1


def _runtime(tmp_path: Path):
    app = create_app(
        HttpAppSettings(
            auth_token=None,
            session_directory=tmp_path / "sessions",
            agent_factory=lambda _record: RuntimeAgent(RecordingProvider(), []),
        )
    )
    registry = app.state.runtime_registry
    registry.store.save("owned", [], root=tmp_path, title="Named")
    registry.pending_inputs.admit(
        "owned",
        PromptAdmissionRequest.model_validate(
            {"id": "input", "prompt": {"text": "hello"}, "resume": False}
        ),
    )
    assert registry.pending_inputs.pop_next("owned", allow_queue=True) is not None
    return registry, registry.get_or_start("owned")


def _execution() -> TurnExecution:
    return TurnExecution(
        turn_id=1,
        admission=AdmissionRecord(
            id="input",
            session_id="owned",
            prompt="hello",
            delivery="queue",
            fingerprint="fixture",
            time_created="2026-01-01T00:00:00+00:00",
            admitted_seq=1,
        ),
        started_at="2026-01-01T00:00:00+00:00",
        started_monotonic=monotonic(),
        stop_event=Event(),
        retired_event=Event(),
        cold_start=False,
        automatic_title=False,
    )
