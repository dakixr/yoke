from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from yoke.agent.tools.context import resolve_model_identity
from yoke.ai.providers.base import provider_identity
from yoke.daemon.app_state import DaemonAppState, install_daemon_state
from yoke.http.app import HttpAppSettings, create_app
from yoke.http.models.session import SessionCreateRequest
from yoke.http.routes.event import stream_events
from yoke.http.runtime.factory import build_http_session_agent
from yoke.http.runtime.ownership import close_owned_agent
from yoke.http.server import is_loopback_host, run_server
from yoke.http.services.event_broker import GlobalEventBroker, live_event
from yoke.http.services.privacy import SessionPrivacy
from yoke.http.services.session_startup import SessionStartup
from yoke.session import SessionStore


def test_cli_startup_preserves_unnamed_plugin_registration(tmp_path: Path) -> None:
    directory = Path.home() / ".yoke" / "providers"
    directory.mkdir(parents=True)
    (directory / "acme.py").write_text(
        """
from types import SimpleNamespace
from yoke.agent.models import Message

class Backend:
    def __init__(self, number):
        self.number = number
        self.closed = False

    def complete(self, messages, tools):
        if self.closed:
            raise RuntimeError(f"backend {self.number} is closed")
        return Message.assistant(f"served by backend {self.number}")

class Acme:
    config = SimpleNamespace(model="demo", provider_name="acme-tools")

    def __init__(self):
        self.backend = Backend(0)

    @property
    def complete(self):
        return self.backend.complete

    def start_turn(self):
        self.backend.closed = True
        self.backend = Backend(self.backend.number + 1)

    def close(self):
        self.backend.closed = True

def register_provider(context):
    return Acme()
""",
        encoding="utf-8",
    )
    store = SessionStore(tmp_path / "sessions", migrate=True)
    store.save("plugin-session", [], root=tmp_path)
    request = SessionCreateRequest.model_validate(
        {
            "location": {"directory": str(tmp_path)},
            "selection": {"provider": "acme", "model": "demo"},
            "startup": True,
        }
    )
    SessionStartup(store, SessionPrivacy()).initialize("plugin-session", request)

    record = store.load("plugin-session")
    assert (record.provider_name, record.model_id) == ("acme", "demo")
    agent = build_http_session_agent(record)
    try:
        assert provider_identity(agent.provider).name == "unknown"
        assert resolve_model_identity(agent.provider).provider_name == "acme-tools"
        assert agent.run("hello").output == "served by backend 1"
        assert agent.run("hello again").output == "served by backend 2"
    finally:
        close_owned_agent(agent, description="plugin startup regression test")


@pytest.mark.parametrize("configured_model", ["chosen-model", None])
def test_cli_startup_accepts_catalog_free_base_provider(
    tmp_path: Path, configured_model: str | None
) -> None:
    directory = Path.home() / ".yoke" / "providers"
    directory.mkdir(parents=True)
    (directory / "custom.py").write_text(
        f"""
from pydantic import BaseModel
from yoke.agent.models import Message
from yoke.ai.providers.base import BaseProvider

class Config(BaseModel):
    model: str | None = None

class Custom(BaseProvider):
    provider_name = "custom"
    _owns_client = False

    def __init__(self, config):
        self.config = config

    def _complete_impl(self, messages, tools, *, cancel_requested):
        return Message.assistant(self.config.model or "server default")

    def fork_for_turn(self):
        return Custom(self.config.model_copy())

def register_provider(context):
    return Custom(Config(model={configured_model!r}))
""",
        encoding="utf-8",
    )
    selected_model = configured_model or "default"
    store = SessionStore(tmp_path / "sessions", migrate=True)
    store.save(
        "plugin-session",
        [],
        root=tmp_path,
        provider_name="custom",
        model_id=selected_model,
    )
    request = SessionCreateRequest.model_validate(
        {
            "location": {"directory": str(tmp_path)},
            "selection": {"provider": "custom", "model": selected_model},
            "startup": True,
        }
    )
    SessionStartup(store, SessionPrivacy()).initialize("plugin-session", request)
    record = store.load("plugin-session")
    assert (record.provider_name, record.model_id) == ("custom", selected_model)
    agent = build_http_session_agent(record)
    try:
        identity = provider_identity(agent.provider)
        assert (identity.name, identity.model) == ("custom", configured_model)
        assert agent.run("hello").output == (configured_model or "server default")
    finally:
        close_owned_agent(agent, description="catalog-free plugin startup test")


def test_loopback_detection_rejects_wildcard_and_remote_hosts() -> None:
    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("::1") is True
    assert is_loopback_host("localhost") is True
    assert is_loopback_host("0.0.0.0") is False
    assert is_loopback_host("::") is False
    assert is_loopback_host("example.com") is False


def test_run_server_rejects_remote_bind_without_explicit_opt_in() -> None:
    with pytest.raises(ValueError, match="--allow-remote"):
        run_server(
            host="0.0.0.0",
            port=0,
            auth_token="fixed-token",
            allow_remote=False,
        )


def test_run_server_reports_selected_port_and_closes_socket(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    observed: dict[str, object] = {}

    class FakeServer:
        def __init__(self, _config: object, _broker: object) -> None:
            pass

        def run(self, *, sockets: list[socket.socket]) -> None:
            sock = sockets[0]
            observed["socket"] = sock
            observed["port"] = sock.getsockname()[1]

    monkeypatch.setattr("yoke.http.server._YokeServer", FakeServer)
    monkeypatch.setattr(
        "yoke.http.server.create_app",
        lambda _settings: SimpleNamespace(state=SimpleNamespace(event_broker=object())),
    )
    monkeypatch.chdir(tmp_path)

    result = run_server(
        host="127.0.0.1",
        port=0,
        auth_token="fixed-token",
        allow_remote=False,
    )

    assert result == 0
    output = capsys.readouterr().out
    assert f"127.0.0.1:{observed['port']}" in output
    assert "fixed-token" in output
    observed_socket = observed["socket"]
    assert isinstance(observed_socket, socket.socket)
    assert observed_socket.fileno() == -1


def test_run_server_can_hide_token_and_use_explicit_session_directory(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    observed: dict[str, object] = {}

    class FakeServer:
        def __init__(self, _config: object, _broker: object) -> None:
            pass

        def run(self, *, sockets: list[object]) -> None:
            assert sockets

    def fake_create_app(settings: HttpAppSettings):
        observed["settings"] = settings
        return SimpleNamespace(state=SimpleNamespace(event_broker=object()))

    monkeypatch.setattr("yoke.http.server._YokeServer", FakeServer)
    monkeypatch.setattr("yoke.http.server.create_app", fake_create_app)

    session_directory = tmp_path / "dedicated-sessions"
    result = run_server(
        host="127.0.0.1",
        port=0,
        auth_token="fixed-token",
        allow_remote=False,
        session_directory=session_directory,
        show_token=False,
    )

    assert result == 0
    assert "fixed-token" not in capsys.readouterr().out
    settings = observed["settings"]
    assert isinstance(settings, HttpAppSettings)
    assert settings.session_directory == session_directory


def test_run_server_is_quiet_by_default_and_verbose_enables_uvicorn_logs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    configs: list[object] = []

    class FakeServer:
        def __init__(self, config: object, _broker: object) -> None:
            configs.append(config)

        def run(self, *, sockets: list[object]) -> None:
            assert sockets

    monkeypatch.setattr("yoke.http.server._YokeServer", FakeServer)
    monkeypatch.setattr(
        "yoke.http.server.create_app",
        lambda _settings: SimpleNamespace(state=SimpleNamespace(event_broker=object())),
    )
    monkeypatch.chdir(tmp_path)

    run_server(
        host="127.0.0.1",
        port=0,
        auth_token="fixed-token",
        allow_remote=False,
    )
    quiet = configs.pop()
    assert getattr(quiet, "log_level") == "warning"
    assert getattr(quiet, "access_log") is False

    run_server(
        host="127.0.0.1",
        port=0,
        auth_token="fixed-token",
        allow_remote=False,
        verbose=True,
    )
    verbose = configs.pop()
    assert getattr(verbose, "log_level") == "info"
    assert getattr(verbose, "access_log") is True


def test_run_server_open_launches_browser_with_session_scoped_token(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    opened: list[str] = []

    class FakeServer:
        def __init__(self, _config: object, _broker: object) -> None:
            pass

        def run(self, *, sockets: list[object]) -> None:
            assert sockets

    monkeypatch.setattr("yoke.http.server._YokeServer", FakeServer)
    monkeypatch.setattr(
        "yoke.http.server.webbrowser.open",
        lambda url, **_kwargs: opened.append(url) or True,
    )
    monkeypatch.chdir(tmp_path)

    result = run_server(
        host="0.0.0.0",
        port=0,
        auth_token="fixed token/with?chars",
        allow_remote=True,
        open_browser=True,
    )

    assert result == 0
    assert len(opened) == 1
    parsed = urlparse(opened[0])
    assert parsed.hostname == "127.0.0.1"
    assert parsed.port is not None
    assert parsed.query == ""
    assert parse_qs(parsed.fragment) == {"token": ["fixed token/with?chars"]}


def test_event_broker_close_releases_live_subscribers() -> None:
    async def scenario() -> None:
        broker = GlobalEventBroker()
        subscription = broker.subscribe()
        broker.close()
        assert await asyncio.wait_for(subscription.queue.get(), timeout=0.2) is None

    asyncio.run(scenario())


def test_event_broker_close_releases_subscriber_with_full_queue() -> None:
    async def scenario() -> None:
        broker = GlobalEventBroker(queue_size=1)
        subscription = broker.subscribe()
        subscription.queue.put_nowait(live_event("queued", {}))

        broker.close()
        await asyncio.sleep(0)

        assert subscription.closed is True
        assert subscription.queue.qsize() == 1
        assert await asyncio.wait_for(subscription.queue.get(), timeout=0.2) is None

    asyncio.run(scenario())


def test_event_broker_unsubscribe_removes_and_releases_subscriber() -> None:
    async def scenario() -> None:
        broker = GlobalEventBroker(queue_size=1)
        subscription = broker.subscribe()
        subscription.queue.put_nowait(live_event("queued", {}))

        broker.unsubscribe(subscription)
        await asyncio.sleep(0)

        assert subscription.closed is True
        assert subscription.id not in broker._subscriptions
        assert subscription.queue.qsize() == 1
        assert await asyncio.wait_for(subscription.queue.get(), timeout=0.2) is None

    asyncio.run(scenario())


def test_slow_consumer_stream_closes_after_resync_with_single_slot_queue() -> None:
    async def scenario() -> None:
        broker = GlobalEventBroker(queue_size=1)
        app = FastAPI()
        app.state.event_broker = broker
        app.state.server_instance_id = "test-server"
        install_daemon_state(app, DaemonAppState())
        response = await stream_events(Request({"type": "http", "app": app}))
        body = aiter(response.body_iterator)
        connected = await anext(body)
        assert isinstance(connected, str)
        assert "server.connected" in connected

        broker.publish(live_event("first", {}))
        broker.publish(live_event("second", {}))
        await asyncio.sleep(0)

        resync = await asyncio.wait_for(anext(body), timeout=0.5)
        assert isinstance(resync, str)
        assert "server.resyncRequired" in resync
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(body), timeout=0.5)
        assert not broker._subscriptions

    asyncio.run(scenario())


def test_packaged_web_app_routes_and_assets_share_api_origin(tmp_path: Path) -> None:
    client = TestClient(
        create_app(
            HttpAppSettings(
                auth_token="fixed-token",
                session_directory=tmp_path / "sessions",
            )
        )
    )

    for path in ("/", "/new", "/session/example", "/settings"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-type"].startswith("text/html")
        assert 'id="app"' in response.text
        assert "/assets/js/main.js" in response.text

    asset = client.get("/assets/js/main.js")
    assert asset.status_code == 200
    assert asset.headers["cache-control"] == "no-store"
    assert asset.headers["content-type"].startswith("text/javascript")

    controller_asset = client.get("/assets/js/state/controller.js")
    assert controller_asset.status_code == 200

    math_module = client.get("/assets/vendor/katex/katex.mjs")
    assert math_module.status_code == 200
    assert math_module.headers["cache-control"] == "no-store"
    assert "javascript" in math_module.headers["content-type"]
    math_styles = client.get("/assets/vendor/katex/katex.min.css")
    assert math_styles.status_code == 200
    assert math_styles.headers["cache-control"] == "no-store"
    assert math_styles.headers["content-type"].startswith("text/css")

    missing = client.get("/assets/not-real.js")
    assert missing.status_code == 404
    unknown = client.get("/not-an-app-route")
    assert unknown.status_code == 404

    denied = client.get("/api/v1/capabilities")
    assert denied.status_code == 401
    schema = client.get("/api/v1/openapi.json").json()
    assert "/" not in schema["paths"]
    assert "/session/{session_id}" not in schema["paths"]
