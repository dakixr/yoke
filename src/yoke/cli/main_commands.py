"""Typer command handlers for the yoke CLI."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

import typer

from yoke.cli.commands.resume import register_resume_command
from yoke.cli.main_core import CWD, _run_lazy_typer_app, build_cli_args
from yoke.cli.main_utility_commands import register_utility_commands

_DELEGATE_CONTEXT_SETTINGS: dict[str, object] = {
    "allow_extra_args": True,
    "ignore_unknown_options": True,
    "help_option_names": [],
}


def register_commands(app: typer.Typer) -> None:
    """Attach all CLI command handlers to *app*."""
    register_utility_commands(app)
    _register_root_callback(app)
    _register_login_command(app)
    _register_serve_command(app)
    _register_acp_command(app)
    register_resume_command(app)
    _register_session_handoff_command(app)
    _register_delegate_commands(app)


def _register_root_callback(app: typer.Typer) -> None:
    """Run the interactive or headless terminal when no subcommand is given."""

    @app.callback()
    def cli(
        ctx: typer.Context,
        prompt: Annotated[
            str | None,
            typer.Option("--prompt", help="Prompt to seed the session with."),
        ] = None,
        headless: Annotated[
            bool,
            typer.Option(
                "--headless",
                "-p",
                help=(
                    "Run one non-interactive prompt and exit. "
                    "Requires --prompt or piped stdin."
                ),
            ),
        ] = False,
        session: Annotated[
            str | None,
            typer.Option(
                "--session",
                help=(
                    "Persist the conversation in SQLite, keyed by this session name."
                ),
            ),
        ] = None,
        fork_session_id: Annotated[
            str | None,
            typer.Option(
                "--fork",
                help="Start by forking an existing session id into a new persisted session.",
            ),
        ] = None,
        model: Annotated[
            str | None,
            typer.Option(
                "--model",
                help=(
                    "Model selection as `provider-name:model-name[:thinking-effort]`. "
                    "You can also pass just `model-name` to let yoke pick a "
                    "provider from available credentials."
                ),
            ),
        ] = None,
        root: Annotated[
            Path,
            typer.Option(
                "--root",
                help="Workspace root for tools.",
                file_okay=False,
                dir_okay=True,
                resolve_path=True,
            ),
        ] = CWD,
        skill: Annotated[
            list[str] | None,
            typer.Option("--skill", help="Preload a skill by name."),
        ] = None,
        image: Annotated[
            list[str] | None,
            typer.Option(
                "--image",
                help=(
                    "Attach a local image to the initial prompt. "
                    "Repeat for multiple images."
                ),
            ),
        ] = None,
    ) -> None:
        skill = [] if skill is None else skill
        image = [] if image is None else image
        if ctx.invoked_subcommand is not None:
            return
        if session is not None and fork_session_id is not None:
            import click

            click.echo("Error: --fork cannot be used with --session.", err=True)
            raise typer.Exit(1)
        if headless:
            from yoke.cli.backend.startup import run_daemon_headless as run_terminal
        else:
            from yoke.cli.backend.startup import run_daemon_interactive as run_terminal

        raise typer.Exit(
            run_terminal(
                build_cli_args(
                    prompt=prompt,
                    headless=headless,
                    session=session,
                    fork_session_id=fork_session_id,
                    model=model,
                    root=root,
                    skills=tuple(skill),
                    images=tuple(image),
                )
            )
        )


def _register_login_command(app: typer.Typer) -> None:
    """Attach ``yoke login``."""

    @app.command()
    def login(
        name: Annotated[
            str,
            typer.Argument(help="Provider name to login to (e.g. codex)."),
        ],
    ) -> None:
        """Interactively store credentials for a provider."""
        from yoke.cli.providers.app import providers_login

        providers_login(name)


def _register_serve_command(app: typer.Typer) -> None:
    """Attach ``yoke serve``."""

    @app.command()
    def serve(
        host: Annotated[
            str,
            typer.Option("--host", help="HTTP bind host. Defaults to loopback only."),
        ] = "127.0.0.1",
        port: Annotated[
            int | None,
            typer.Option(
                "--port",
                min=0,
                max=65535,
                help=(
                    "HTTP port. Use 0 for an ephemeral port. Defaults to 8765, "
                    "or 8770 (YOKE_DAEMON_PORT) with --daemon."
                ),
            ),
        ] = None,
        token: Annotated[
            str | None,
            typer.Option(
                "--token",
                envvar="YOKE_HTTP_TOKEN",
                help="Bearer token. Generated when omitted.",
            ),
        ] = None,
        allow_remote: Annotated[
            bool,
            typer.Option(
                "--allow-remote",
                help="Permit binding to a non-loopback host.",
            ),
        ] = False,
        open_browser: Annotated[
            bool,
            typer.Option(
                "--open",
                help="Open the web UI with the bearer token already configured.",
            ),
        ] = False,
        verbose: Annotated[
            bool,
            typer.Option(
                "--verbose",
                help="Show Uvicorn lifecycle and access logs.",
            ),
        ] = False,
        session_dir: Annotated[
            Path | None,
            typer.Option(
                "--session-dir",
                envvar="YOKE_HTTP_SESSION_DIR",
                help="Session storage directory. Defaults to Yoke's normal session store.",
                file_okay=False,
                dir_okay=True,
            ),
        ] = None,
        show_token: Annotated[
            bool,
            typer.Option(
                "--show-token/--hide-token",
                help="Print the bearer token at startup.",
            ),
        ] = True,
        daemon: Annotated[
            bool,
            typer.Option(
                "--daemon",
                help=(
                    "Run the per-user daemon: Unix socket plus 127.0.0.1 TCP, "
                    "token in ~/.yoke/daemon.json. Clients start it on demand."
                ),
            ),
        ] = False,
        no_idle_exit: Annotated[
            bool,
            typer.Option(
                "--no-idle-exit",
                help="With --daemon, keep running with no clients (for systemd).",
            ),
        ] = False,
    ) -> None:
        """Run the process-wide Yoke HTTP API."""
        import click

        resolved_session_dir = (
            session_dir.expanduser().resolve() if session_dir is not None else None
        )
        if daemon:
            from yoke.daemon.server import run_daemon_from_environment

            try:
                result = run_daemon_from_environment(
                    port=port,
                    idle_exit=not no_idle_exit,
                    verbose=verbose,
                    session_directory=resolved_session_dir,
                )
            except (OSError, ValueError) as exc:
                click.echo(f"Error: {exc}", err=True)
                raise typer.Exit(1) from exc
            raise typer.Exit(result)
        if no_idle_exit:
            click.echo("Error: --no-idle-exit requires --daemon.", err=True)
            raise typer.Exit(2)

        from yoke.http.server import run_server

        try:
            result = run_server(
                host=host,
                port=8765 if port is None else port,
                auth_token=token,
                allow_remote=allow_remote,
                open_browser=open_browser,
                verbose=verbose,
                session_directory=resolved_session_dir,
                show_token=show_token,
            )
        except (OSError, ValueError) as exc:
            click.echo(f"Error: {exc}", err=True)
            raise typer.Exit(1) from exc
        raise typer.Exit(result)


def _register_acp_command(app: typer.Typer) -> None:
    """Attach ``yoke acp``."""

    @app.command()
    def acp(
        url: Annotated[
            str | None,
            typer.Option(
                "--url",
                envvar="YOKE_ACP_URL",
                help="Explicit HTTP server URL. Otherwise discover or start the local daemon.",
            ),
        ] = None,
        token: Annotated[
            str | None,
            typer.Option(
                "--token",
                envvar="YOKE_ACP_TOKEN",
                help="Bearer token for the Yoke HTTP daemon. Prefer the environment variable.",
                hidden=True,
            ),
        ] = None,
    ) -> None:
        """Serve Yoke over Agent Client Protocol on stdio."""
        import click

        from yoke.acp.runner import run_acp, run_acp_with_daemon

        if not url:
            raise typer.Exit(run_acp_with_daemon())
        if not token:
            click.echo(
                "Error: an explicit ACP URL requires YOKE_ACP_TOKEN or --token.",
                err=True,
            )
            raise typer.Exit(2)
        raise typer.Exit(run_acp(url, token))


def _register_session_handoff_command(app: typer.Typer) -> None:
    """Attach ``yoke session-handoff``."""

    @app.command("session-handoff")
    def session_handoff(
        session_id: Annotated[
            str,
            typer.Argument(help="Persisted Yoke session id to hand off."),
        ],
        output_format: Annotated[
            str,
            typer.Option(
                "--format",
                help="Output format: markdown or json.",
            ),
        ] = "markdown",
        tail: Annotated[
            int | None,
            typer.Option(
                "--tail",
                min=1,
                help="Keep the last N user turns and their assistant/tool activity.",
            ),
        ] = None,
        tool_detail: Annotated[
            str,
            typer.Option(
                "--tool-detail",
                help="Tool call/result detail: compact or full.",
            ),
        ] = "compact",
        max_chars: Annotated[
            int,
            typer.Option(
                "--max-chars",
                min=10_000,
                max=2_000_000,
                help="Maximum approximate handoff size in characters.",
            ),
        ] = 64_000,
    ) -> None:
        """Print portable active-branch context for another agent."""
        import click

        from yoke.session.handoff import (
            build_session_handoff,
            render_session_handoff_markdown,
        )

        normalized_format = output_format.strip().casefold()
        if normalized_format not in {"markdown", "json"}:
            click.echo("Error: --format must be markdown or json.", err=True)
            raise typer.Exit(2)
        normalized_tool_detail = tool_detail.strip().casefold()
        if normalized_tool_detail not in {"compact", "full"}:
            click.echo("Error: --tool-detail must be compact or full.", err=True)
            raise typer.Exit(2)
        resolved_tool_detail: Literal["compact", "full"] = (
            "full" if normalized_tool_detail == "full" else "compact"
        )
        try:
            handoff = build_session_handoff(
                session_id,
                max_chars=max_chars,
                tail=tail,
                tool_detail=resolved_tool_detail,
            )
        except (OSError, ValueError) as exc:
            click.echo(f"Error: {exc}", err=True)
            raise typer.Exit(1) from exc
        if normalized_format == "json":
            click.echo(handoff.model_dump_json(indent=2))
            return
        click.echo(render_session_handoff_markdown(handoff), nl=False)


def _register_delegate_commands(app: typer.Typer) -> None:
    """Attach the lazily imported sub-application commands."""

    @app.command(
        context_settings=_DELEGATE_CONTEXT_SETTINGS,
        help="Inspect, back up, and import into the session database.",
    )
    def db(ctx: typer.Context) -> None:
        """Delegate to the database sub-application."""
        from yoke.cli.db_app import db_app

        raise typer.Exit(_run_lazy_typer_app(db_app, list(ctx.args), "yoke db"))

    @app.command(
        name="daemon",
        context_settings=_DELEGATE_CONTEXT_SETTINGS,
        help="Show, restart or stop the per-user Yoke daemon.",
    )
    def daemon_command(ctx: typer.Context) -> None:
        """Delegate to the daemon sub-application."""
        from yoke.cli.daemon_app import daemon_app

        raise typer.Exit(_run_lazy_typer_app(daemon_app, list(ctx.args), "yoke daemon"))

    @app.command(
        context_settings=_DELEGATE_CONTEXT_SETTINGS,
        help="Manage dynamically loaded tools.",
    )
    def tools(ctx: typer.Context) -> None:
        """Delegate to the tools sub-application."""
        from yoke.cli.tools.app import tools_app

        raise typer.Exit(_run_lazy_typer_app(tools_app, list(ctx.args), "yoke tools"))

    @app.command(
        context_settings=_DELEGATE_CONTEXT_SETTINGS,
        help="Inspect available models and configure the default model.",
    )
    def models(ctx: typer.Context) -> None:
        """Delegate to the models sub-application."""
        from yoke.cli.models_app import models_app

        raise typer.Exit(_run_lazy_typer_app(models_app, list(ctx.args), "yoke models"))

    @app.command(
        context_settings=_DELEGATE_CONTEXT_SETTINGS,
        help="Manage dynamically loaded providers.",
    )
    def providers(ctx: typer.Context) -> None:
        """Delegate to the providers sub-application."""
        from yoke.cli.providers.app import providers_app

        raise typer.Exit(
            _run_lazy_typer_app(providers_app, list(ctx.args), "yoke providers")
        )

    @app.command(
        context_settings=_DELEGATE_CONTEXT_SETTINGS,
        help=(
            "Manage skills. The CLI discovers built-in skills from the yoke "
            "codebase plus <repo>/.yoke/skills and ~/.yoke/skills by default."
        ),
    )
    def skills(ctx: typer.Context) -> None:
        """Delegate to the skills sub-application."""
        from yoke.cli.skills_app import skills_app

        raise typer.Exit(_run_lazy_typer_app(skills_app, list(ctx.args), "yoke skills"))
