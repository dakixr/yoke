"""Apply an explicit patch with file preconditions, then run named checks."""

from __future__ import annotations

import asyncio
import difflib
import json
import shutil
import subprocess
import tempfile
import time
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import cast

from anyio.to_thread import run_sync
from pydantic import Field, model_validator

from yoke.agent.tools.apply_patch import ApplyPatchTool
from yoke.agent.tools.apply_patch.parser import PatchParser
from yoke.agent.tools.apply_patch.types import UpdateFileOp
from yoke.mcp_server.execution.models import Request
from yoke.mcp_server.recipes.workspace import Dispatch, file_hash


class Check(Request):
    name: str = Field(min_length=1)
    argv: list[str] = Field(min_length=1, max_length=64)


class CheckPatch(Request):
    input: str = Field(min_length=1)
    expected_hashes: dict[str, str | None]
    checks: list[Check] = Field(min_length=1, max_length=8)
    timeout_seconds: int = Field(default=120, ge=1, le=300)

    @model_validator(mode="after")
    def validate_manifest(self) -> CheckPatch:
        paths: set[str] = set()
        for operation in PatchParser(self.input).parse():
            paths.add(operation.path)
            if isinstance(operation, UpdateFileOp) and operation.move_to:
                paths.add(operation.move_to)
        if paths != set(self.expected_hashes):
            raise ValueError(
                "expected_hashes must cover exactly every patched source and destination; null means absent"
            )
        if len({check.name for check in self.checks}) != len(self.checks):
            raise ValueError("Check names must be unique")
        return self


async def check_patch(
    root: Path,
    request: CheckPatch,
    dispatch: Dispatch,
    patch_lock: AbstractAsyncContextManager[None],
    job_root: Path,
) -> dict[str, object]:
    """Verify file hashes, launch gated verification runner, apply patch, release runner."""
    paths = {name: (root / name).resolve() for name in request.expected_hashes}
    async with patch_lock:
        before, changed = _snapshot_before(paths, request.expected_hashes)
        if changed is not None:
            return {
                "ok": False,
                "status": "skipped",
                "error": f"File changed: {changed}",
                "checks": [],
            }
        directory = _prepare_job(
            job_root,
            {
                "root": str(root),
                "checks": [check.model_dump() for check in request.checks],
                "timeout": request.timeout_seconds,
                "before": before,
            },
        )
        return await _run_gated_patch(root, request, paths, dispatch, directory)


def _snapshot_before(
    paths: dict[str, Path], expected_hashes: dict[str, str | None]
) -> tuple[dict[str, str], str | None]:
    before: dict[str, str] = {}
    for name, path in paths.items():
        if file_hash(path) != expected_hashes[name]:
            return {}, name
        if path.exists() and path.stat().st_size > 4 * 1024 * 1024:
            raise ValueError("Patch recipe files must be at most 4 MiB")
        before[name] = path.read_text() if path.exists() else ""
    return before, None


async def _run_gated_patch(
    root: Path,
    request: CheckPatch,
    paths: dict[str, Path],
    dispatch: Dispatch,
    directory: Path,
) -> dict[str, object]:
    execution: dict[str, object] = {}
    patch: dict[str, object] = {"ok": False, "status": "not_applied"}
    released = False
    try:
        execution = await dispatch(
            "python_exec",
            {
                "code": (
                    "from yoke.mcp_server.recipes.patch import run_job\n"
                    f"run_job({str(directory)!r})\n"
                ),
                "timeout": len(request.checks) * request.timeout_seconds + 40,
                "mode": "background",
                "max_output_tokens": 8000,
            },
        )
        if not execution.get("ok") or not execution.get("running"):
            raise RuntimeError("Verification runner could not be started")
        await _wait_for_ready(directory)
        _recheck_hashes(paths, request.expected_hashes)
        tool = ApplyPatchTool.bind(root=root).parse_arguments({"input": request.input})
        patch = await run_sync(tool.execute)
        if not patch.get("ok"):
            return {"ok": False, "patch": patch, "checks": [], "recipe_version": 1}
        (directory / "go").touch()
        released = True
        return {
            "ok": True,
            "recipe_version": 1,
            "patch": patch,
            "status": "running",
            "execution": execution,
            "report": "Use process_read for the child report containing check outcomes, final diff and hashes.",
        }
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        return {
            "ok": False,
            "recipe_version": 1,
            "status": "error" if patch.get("ok") else "skipped",
            "patch": patch,
            "execution": execution,
            "checks": [],
            "error": str(exc) or "Verification startup timed out",
        }
    finally:
        if not released:
            shutil.rmtree(directory, ignore_errors=True)
            session = execution.get("session_id")
            if session is not None:
                await asyncio.shield(
                    dispatch("process_cancel", {"session_id": session})
                )


async def _wait_for_ready(directory: Path) -> None:
    async with asyncio.timeout(10):
        while not (directory / "ready").exists():
            await asyncio.sleep(0.02)


def _recheck_hashes(
    paths: dict[str, Path], expected_hashes: dict[str, str | None]
) -> None:
    for name, path in paths.items():
        if file_hash(path) != expected_hashes[name]:
            raise ValueError(f"File changed during verification startup: {name}")


def _prepare_job(root: Path, specification: dict[str, object]) -> Path:
    directory = Path(tempfile.mkdtemp(prefix="patch-", dir=root))
    try:
        path = directory / "job.json"
        path.write_text(json.dumps(specification), encoding="utf-8")
        path.chmod(0o600)
        return directory
    except BaseException:
        shutil.rmtree(directory)
        raise


def run_job(directory: str) -> None:
    """Child-side entrypoint: acknowledge readiness, wait for release, run checks."""
    from yoke.mcp_server.execution.client import output

    job = Path(directory)
    try:
        specification = json.loads((job / "job.json").read_text(encoding="utf-8"))
        (job / "ready").touch()
        deadline = time.monotonic() + 30
        while not (job / "go").exists():
            if not job.exists() or time.monotonic() >= deadline:
                raise RuntimeError("Patch verification was not released by its parent")
            time.sleep(0.02)
        output.emit(
            _run_checks(
                root=str(specification["root"]),
                checks=cast(list[dict[str, object]], specification["checks"]),
                timeout=int(specification["timeout"]),
                before=cast(dict[str, str], specification["before"]),
            )
        )
    finally:
        shutil.rmtree(job, ignore_errors=True)


def _run_checks(
    *,
    root: str,
    checks: list[dict[str, object]],
    timeout: int,
    before: dict[str, str],
) -> dict[str, object]:
    results: list[dict[str, object]] = []
    failed = False
    for check in checks:
        if failed:
            results.append({"name": check["name"], "status": "skipped"})
            continue
        outcome, failed = _run_single_check(check, root=root, timeout=timeout)
        results.append(outcome)
    diff, hashes = _collect_diff_and_hashes(root, before)
    return {
        "ok": not failed,
        "status": "complete",
        "recipe_version": 1,
        "checks": results,
        "diff": diff,
        "hashes": hashes,
    }


def _run_single_check(
    check: dict[str, object], *, root: str, timeout: int
) -> tuple[dict[str, object], bool]:
    name = str(check["name"])
    argv = cast(list[str], check["argv"])
    try:
        completed = subprocess.run(argv, cwd=root, timeout=timeout, check=False)
        failed = completed.returncode != 0
        return (
            {
                "name": name,
                "status": "error" if failed else "ok",
                "exit_code": completed.returncode,
            },
            failed,
        )
    except subprocess.TimeoutExpired:
        return (
            {
                "name": name,
                "status": "unknown",
                "error": "Check timed out; side effects may have occurred",
            },
            True,
        )
    except OSError as exc:
        return ({"name": name, "status": "error", "error": str(exc)}, True)


def _collect_diff_and_hashes(
    root: str, before: dict[str, str]
) -> tuple[str, dict[str, str | None]]:
    diff: list[str] = []
    hashes: dict[str, str | None] = {}
    for name, text in before.items():
        path = (Path(root) / name).resolve()
        after = (
            path.read_text()
            if path.is_file() and path.stat().st_size <= 4 * 1024 * 1024
            else ""
        )
        diff.extend(
            difflib.unified_diff(
                text.splitlines(True),
                after.splitlines(True),
                fromfile=name,
                tofile=name,
            )
        )
        hashes[name] = file_hash(path)
    return "".join(diff), hashes
