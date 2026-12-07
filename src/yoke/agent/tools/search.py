"""Tools for listing files, finding paths, and grepping content."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable
from fnmatch import fnmatch
from heapq import nsmallest
from itertools import islice
from pathlib import Path
from typing import override

from pydantic import Field

from yoke.agent.truncate import truncate_line

from .base import DEFAULT_GLOB, WorkspaceTool


def _walk_paths(path: Path) -> Iterable[Path]:
    yield path
    if path.is_file():
        return
    for root, dirs, files in os.walk(path):
        dirs[:] = sorted(entry for entry in dirs if entry != ".git")
        current_root = Path(root)
        for name in sorted(files):
            yield current_root / name
        for name in dirs:
            yield current_root / name


def _iter_git_files(
    workspace_root: Path, path: Path, *, glob: str
) -> list[Path] | None:
    try:
        relative = path.relative_to(workspace_root)
    except ValueError:
        return None
    pathspec = str(relative) if relative.parts else "."
    try:
        completed = subprocess.run(
            [
                "git",
                "-C",
                str(workspace_root),
                "ls-files",
                "--cached",
                "--others",
                "--exclude-standard",
                "--full-name",
                "--",
                pathspec,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None

    resolved_path = path.resolve()
    seen: set[Path] = set()
    candidates: list[Path] = []
    for line in completed.stdout.splitlines():
        candidate = (workspace_root / line).resolve()
        if not candidate.exists() or not candidate.is_file():
            continue
        if candidate != resolved_path and resolved_path not in candidate.parents:
            continue
        if candidate not in seen and fnmatch(candidate.name, glob):
            seen.add(candidate)
            candidates.append(candidate)
    return candidates


def _iter_matching_files(
    workspace_root: Path, path: Path, *, glob: str = DEFAULT_GLOB
) -> Iterable[Path]:
    if path.is_file():
        if fnmatch(path.name, glob):
            yield path
        return
    git_candidates = _iter_git_files(workspace_root, path, glob=glob)
    if git_candidates is not None:
        yield from git_candidates
        return
    for root, dirs, files in os.walk(path):
        dirs[:] = sorted(entry for entry in dirs if entry != ".git")
        current_root = Path(root)
        for name in sorted(files):
            if fnmatch(name, glob):
                yield current_root / name


class LsTool(WorkspaceTool):
    """Tool that lists files and directories under a given path."""

    name = "ls"
    description = (
        "List files and directories under a path. Relative paths "
        "resolve from the configured root."
    )

    path: str = Field(default=".", min_length=1)
    recursive: bool = False
    limit: int = Field(default=200, ge=1, le=5_000)

    @override
    def execute(self) -> dict[str, object]:
        """List directory entries and return them."""
        try:
            path = self._resolve_path(self.path)
            if path.is_file():
                entries = [self._display_path(path)]
                truncated = False
            else:
                iterator = (
                    _walk_paths(path)
                    if self.recursive
                    else nsmallest(self.limit + 1, path.iterdir())
                )
                entries = [
                    self._display_path(entry)
                    for entry in islice(
                        (entry for entry in iterator if entry != path),
                        self.limit + 1,
                    )
                ]
                truncated = len(entries) > self.limit
                if truncated:
                    entries.pop()
            result = self._success(entries=entries)
            if self.recursive:
                result["recursive"] = True
            if truncated:
                result["truncated"] = True
            return result
        except Exception as exc:  # noqa: BLE001 - tool failures are returned to the model as error results
            return self._error(str(exc), path=self.path)


class FindTool(WorkspaceTool):
    """Tool that finds files or directories by glob pattern."""

    name = "find"
    description = "Find files or directories whose displayed path matches a glob."

    path: str = Field(default=".", min_length=1)
    pattern: str = Field(min_length=1)
    limit: int = Field(default=100, ge=1, le=5_000)

    @override
    def execute(self) -> dict[str, object]:
        """Find matching files and return their paths."""
        try:
            path = self._resolve_path(self.path)
            matches: list[str] = []
            for candidate in _walk_paths(path):
                relative = self._display_path(candidate)
                if fnmatch(relative, self.pattern) or fnmatch(
                    candidate.name, self.pattern
                ):
                    matches.append(relative)
                if len(matches) > self.limit:
                    break
            truncated = len(matches) > self.limit
            if truncated:
                matches.pop()
            result = self._success()
            if matches:
                result["matches"] = matches
            if truncated:
                result["truncated"] = True
            return result
        except Exception as exc:  # noqa: BLE001 - tool failures are returned to the model as error results
            return self._error(str(exc), path=self.path, pattern=self.pattern)


class GrepTool(WorkspaceTool):
    """Tool that searches text files using a regular expression."""

    name = "grep"
    description = (
        "Search text files with a regular expression. Relative paths "
        "resolve from the configured root."
    )

    path: str = Field(default=".", min_length=1)
    pattern: str = Field(min_length=1)
    glob: str = Field(default=DEFAULT_GLOB, min_length=1)
    limit: int = Field(default=50, ge=1, le=5_000)

    @override
    def execute(self) -> dict[str, object]:
        """Search files for the regex pattern and return matches."""
        try:
            root = self._resolve_path(self.path)
            regex = re.compile(self.pattern)
            files: list[dict[str, object]] = []
            match_count = 0
            truncated = False
            for candidate in _iter_matching_files(
                self._require_live_root(), root, glob=self.glob
            ):
                try:
                    text = candidate.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                file_matches, match_count, truncated = _grep_file(
                    text, regex, match_count=match_count, limit=self.limit
                )
                if file_matches:
                    files.append(
                        {
                            "path": self._display_path(candidate),
                            "matches": file_matches,
                        }
                    )
                if truncated:
                    break
            result = self._success(match_count=match_count)
            if files:
                result["files"] = files
            if truncated:
                result["truncated"] = True
            return result
        except Exception as exc:  # noqa: BLE001 - tool failures are returned to the model as error results
            return self._error(
                str(exc), path=self.path, pattern=self.pattern, glob=self.glob
            )


def _grep_file(
    text: str, regex: re.Pattern[str], *, match_count: int, limit: int
) -> tuple[list[dict[str, object]], int, bool]:
    file_matches: list[dict[str, object]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not regex.search(line):
            continue
        if match_count == limit:
            return file_matches, match_count, True
        rendered_line, line_truncated = truncate_line(line)
        payload: dict[str, object] = {"line": line_number, "text": rendered_line}
        if line_truncated:
            payload["line_truncated"] = True
        file_matches.append(payload)
        match_count += 1
    return file_matches, match_count, False
