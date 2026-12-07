"""Terminal startup configuration resolved by the daemon's CLI resolver."""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from pathlib import Path

import httpx
from rich.text import Text

from yoke.agent.models import Message
from yoke.cli.backend.connection import DaemonRequestError, SessionConnection
from yoke.cli.backend.daemon import DaemonSessionBackend
from yoke.cli.backend.headless import run_headless_prompt
from yoke.cli.config import CLIArgs
from yoke.cli.image_input import resolve_image_path
from yoke.cli.render import OutputStream, build_console, print_error
from yoke.daemon.client import DaemonIncompatible, DaemonUnavailable
from yoke.http.models.catalog import ModelInfo, ModelListResponse
from yoke.http.models.session import (
    SessionCreateResponse,
    SessionInfo,
    SessionListResponse,
    SessionResponse,
)
from yoke.session.repository.utils import new_session_id
from yoke.session.workspace import require_workspace


def create_session(
    connection: SessionConnection, args: CLIArgs, *, root: Path
) -> SessionCreateResponse:
    """Resolve model precedence, skills, diagnostics and private client config."""
    response = connection.request(
        "POST",
        "session",
        json={
            "id": connection.session_id,
            "location": {"directory": str(root)},
            "startup": True,
            "headless": args.headless,
            "skills": list(args.skills),
            "selection": {
                "provider": args.provider_name,
                "model": args.model,
                "reasoningEffort": args.reasoning_effort,
            },
            "client": connection.client_config(),
        },
    )
    return SessionCreateResponse.model_validate(response)


def _models(
    connection: SessionConnection, root: Path, provider: str
) -> list[ModelInfo]:
    """List the provider's models the daemon resolves for this workspace."""
    return ModelListResponse.model_validate(
        connection.request(
            "GET", "model", params={"directory": str(root), "provider": provider}
        )
    ).data


def _session_info(response: dict[str, object]) -> SessionInfo:
    return SessionResponse.model_validate(response).data


def validate_selection(
    connection: SessionConnection, args: CLIArgs, root: Path
) -> None:
    """Reject malformed explicit selections before creating a session."""
    if not args.model:
        return
    from yoke.cli.providers.selection import parse_cli_model_ref

    ref = parse_cli_model_ref(args.model)
    if ref.reasoning_effort is None:
        return
    for model in _models(connection, root, ref.provider_name):
        if model.id == ref.model:
            if ref.reasoning_effort.strip().lower() not in model.reasoning_efforts:
                supported = (
                    ", ".join(model.reasoning_efforts)
                    or "no configurable levels; omit the thinking effort"
                )
                raise ValueError(
                    f"Unsupported thinking effort {ref.reasoning_effort!r} for model {ref.provider_name + ':' + model.id!r}. Supported: {supported}."
                )
            return


def validate_fork_selection(
    connection: SessionConnection, args: CLIArgs, root: Path
) -> None:
    """Reject strict model selections before creating a durable fork."""
    selection = args.model
    if selection is None and args.headless:
        source = _session_info(
            connection.request("GET", f"session/{args.fork_session_id}")
        ).selection
        if source.provider and source.model:
            selection = f"{source.provider}:{source.model}"
    if not selection:
        return
    from yoke.cli.providers.selection import parse_cli_model_ref

    ref = parse_cli_model_ref(selection)
    models = _models(connection, root, ref.provider_name)
    if models and not any(model.id == ref.model for model in models):
        raise ValueError(
            f"Unknown model {ref.model!r} for provider {ref.provider_name!r}."
        )


def _headless_prompt(args: CLIArgs, input_func: Callable[..., str]) -> str:
    """Return the headless prompt from ``--prompt`` or piped stdin."""
    if args.prompt:
        return args.prompt
    if sys.stdin.isatty():
        raise ValueError("Headless mode requires --prompt or prompt text from stdin.")
    prompt = (sys.stdin.read() if input_func is input else input_func()).strip()
    if not prompt:
        raise ValueError("Headless mode requires non-empty prompt text from stdin.")
    return prompt


def _headless_root(
    connection: SessionConnection,
    args: CLIArgs,
    *,
    resume_id: str | None,
    relocate: Path | str | None,
) -> Path:
    """Resolve the workspace a headless run uses, resuming or forking first."""
    root = (
        require_workspace(args.root)
        if not (resume_id or args.session)
        else Path(args.root).expanduser().resolve()
    )
    if resume_id:
        if relocate is not None:
            connection.session_request(
                "POST", "/relocate", json={"directory": str(Path(relocate).resolve())}
            )
        info = _session_info(connection.session_request("GET"))
        return Path(info.location.directory)
    if args.fork_session_id:
        validate_fork_selection(connection, args, root)
        validate_selection(connection, args, root)
        info = _session_info(
            connection.request(
                "POST",
                f"session/{args.fork_session_id}/fork",
                json={
                    "id": connection.session_id,
                    "location": {"directory": str(root)},
                },
            )
        )
        return Path(info.location.directory)
    if args.session:
        try:
            info = _session_info(connection.session_request("GET"))
        except DaemonRequestError as exc:
            if exc.status != 404:
                raise
        else:
            return Path(info.location.directory)
    return root


def run_daemon_headless(
    args: CLIArgs,
    *,
    input_func: Callable[..., str] = input,
    stdout: OutputStream | None = None,
    stderr: OutputStream | None = None,
    resume_id: str | None = None,
    relocate: Path | str | None = None,
) -> int:
    """Run a headless CLI invocation with no local runtime or fallback."""
    output = stdout or sys.stdout
    error = stderr or sys.stderr
    error_console = build_console(error)
    connection = None
    try:
        if relocate is not None and resume_id is None and args.session is None:
            raise ValueError("--relocate requires an explicit session ID.")
        prompt = _headless_prompt(args, input_func)
        connection = SessionConnection(
            resume_id or args.session or new_session_id(),
            warning=lambda text: print_error(error_console, f"Warning: {text}"),
        )
        root = _headless_root(connection, args, resume_id=resume_id, relocate=relocate)
        with connection.startup_lease():
            validate_selection(connection, args, root)
            created = create_session(connection, args, root=root)
            connection.start()
        if created.startup is not None:
            for warning in created.startup.warnings:
                error_console.print(Text(f"Warning: {warning}", style="yellow"))
        images = tuple(resolve_image_path(value, root=root) for value in args.images)
        return run_headless_prompt(
            connection, prompt, image_paths=images, stdout=output, stderr=error
        )
    except (
        ValueError,
        OSError,
        httpx.HTTPError,
        DaemonUnavailable,
        DaemonIncompatible,
    ) as exc:
        print_error(error_console, str(exc))
        return 1
    finally:
        if connection is not None:
            connection.close()


def _print_session_choices(output: OutputStream, sessions: list[SessionInfo]) -> None:
    output_console = build_console(output)
    output_console.print("Sessions:")
    for index, item in enumerate(sessions, 1):
        output_console.print(
            Text(f"{index}. {item.title or 'Untitled session'} ({item.id})")
        )
        if snippet := item.search_snippet:
            preview = Text("   ")
            for match_index, part in enumerate(
                re.split(r"(<mark>.*?</mark>)", snippet, flags=re.DOTALL)
            ):
                preview.append(
                    part[6:-7] if match_index % 2 else part,
                    style="bold" if match_index % 2 else "dim",
                )
            output_console.print(preview)


def _pick_session(
    connection: SessionConnection,
    root: Path,
    *,
    search: str | None,
    all_sessions: bool,
    output: OutputStream,
    input_func: Callable[..., str],
) -> str:
    """List resumable sessions and return the one the user picks."""
    sessions = SessionListResponse.model_validate(
        connection.request(
            "GET",
            "session",
            params={
                "limit": 50,
                **({"search": search} if search else {}),
                **({} if all_sessions else {"directory": str(root)}),
            },
        )
    ).data
    if not sessions:
        raise ValueError(
            "No sessions found."
            if all_sessions
            else "No sessions found for this workspace."
        )
    _print_session_choices(output, sessions)
    choice = input_func("Resume session: ").strip()
    try:
        return sessions[int(choice) - 1].id
    except (ValueError, IndexError) as exc:
        raise ValueError("Invalid session selection.") from exc


def _prepare_existing_session(
    connection: SessionConnection,
    args: CLIArgs,
    root: Path,
    *,
    resume_id: str | None,
    reopen: bool,
) -> Path:
    """Fork or look up the target session and return its workspace root."""
    if args.fork_session_id:
        validate_fork_selection(connection, args, root)
        connection.request(
            "POST",
            f"session/{args.fork_session_id}/fork",
            json={
                "id": connection.session_id,
                "location": {"directory": str(root)},
            },
        )
        return root
    if not reopen:
        return root
    try:
        existing = _session_info(connection.session_request("GET"))
    except DaemonRequestError as exc:
        if resume_id is not None or exc.status != 404:
            raise
        return root
    return Path(existing.location.directory)


def run_daemon_interactive(
    args: CLIArgs,
    *,
    input_func: Callable[..., str] = input,
    stdout: OutputStream | None = None,
    stderr: OutputStream | None = None,
    resume_id: str | None = None,
    picker: bool = False,
    all_sessions: bool = False,
    search: str | None = None,
    relocate: Path | str | None = None,
) -> int:
    """Run basic or prompt-toolkit mode entirely through the daemon."""
    output = stdout or sys.stdout
    error = stderr or sys.stderr
    error_console = build_console(error)
    connection: SessionConnection | None = None
    try:
        if relocate is not None and resume_id is None and args.session is None:
            raise ValueError("--relocate requires an explicit session ID.")
        root = (
            require_workspace(args.root)
            if not (resume_id or args.session or picker)
            else Path(args.root).expanduser().resolve()
        )
        session_id = resume_id or args.session or new_session_id()
        connection = SessionConnection(
            session_id,
            warning=lambda text: print_error(error_console, f"Warning: {text}"),
            cwd=root,
        )
        if picker and resume_id is None and args.session is None:
            session_id = _pick_session(
                connection,
                root,
                search=search,
                all_sessions=all_sessions,
                output=output,
                input_func=input_func,
            )
            connection.select_session(session_id)
        if relocate is not None:
            connection.session_request(
                "POST", "/relocate", json={"directory": str(Path(relocate).resolve())}
            )
        validate_selection(connection, args, root)
        root = _prepare_existing_session(
            connection,
            args,
            root,
            resume_id=resume_id,
            reopen=bool(resume_id or args.session or picker),
        )
        connection.set_cwd(root)
        with connection.startup_lease():
            validate_selection(connection, args, root)
            created = create_session(connection, args, root=root)
            connection.start()
        args.root = str(root)
        backend = DaemonSessionBackend(connection, created.data)
        messages = backend.messages()
        if args.prompt:
            messages.append(Message.user(args.prompt))
        if created.startup is not None:
            for warning in created.startup.warnings:
                error_console.print(Text(f"Warning: {warning}", style="yellow"))
        from yoke.cli.interactive import run_interactive_cli

        return run_interactive_cli(
            args,
            backend,
            messages,
            active_session=backend.session,
            input_func=input_func,
            stdout=output,
            stderr=error,
            replay_session=resume_id is not None or picker,
            replay_messages=messages if resume_id is not None or picker else None,
        )
    except (
        ValueError,
        OSError,
        httpx.HTTPError,
        DaemonIncompatible,
        DaemonUnavailable,
    ) as exc:
        print_error(error_console, str(exc))
        return 1
    finally:
        if connection is not None:
            connection.close()


def run_daemon_cli(
    args: CLIArgs,
    *,
    input_func: Callable[..., str] = input,
    stdout: OutputStream | None = None,
    stderr: OutputStream | None = None,
) -> int:
    """Run the public Python CLI entry point through the daemon."""
    run = run_daemon_headless if args.headless else run_daemon_interactive
    return run(args, input_func=input_func, stdout=stdout, stderr=stderr)
