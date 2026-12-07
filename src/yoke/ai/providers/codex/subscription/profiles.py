"""Codex account profile selection and credential persistence."""

from __future__ import annotations

import contextlib
import json
import os
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path

from yoke._json import is_json_dict
from yoke.ai.providers.base import (
    ProviderError,
)
from yoke.ai.providers.storage import write_private_json

from .models import OAuthCredentials
from .oauth import (
    account_id_from_access_token,
    login_openai_codex,
    refresh_openai_codex_token,
)
from .tokens import CodexAuthFile, CodexSelection, CodexTokens
from .tokens import jwt_exp_millis as _jwt_exp_millis
from .tokens import parse_codex_auth_file as _parse_codex_auth_file
from .tokens import parse_codex_selection as _parse_codex_selection
from .tokens import required_str as _required_str
from .tokens import utc_now_iso as _utc_now_iso


@dataclass(slots=True)
class CodexProfile:
    name: str
    payload: CodexAuthFile

    def credentials(self) -> OAuthCredentials:
        tokens = self._tokens()
        access = _required_str(tokens.get("access_token"), "access_token", self.name)
        refresh = _required_str(tokens.get("refresh_token"), "refresh_token", self.name)
        account_id = tokens.get("account_id")
        if not isinstance(account_id, str) or not account_id:
            account_id = account_id_from_access_token(access)
        expires = _jwt_exp_millis(access)
        return OAuthCredentials(
            access=access,
            refresh=refresh,
            expires=expires,
            account_id=account_id,
        )

    def with_credentials(self, credentials: OAuthCredentials) -> CodexAuthFile:
        updated = self.payload.copy()
        tokens = self._tokens().copy()
        tokens["access_token"] = credentials.access
        tokens["refresh_token"] = credentials.refresh
        tokens["account_id"] = credentials.account_id
        updated["tokens"] = tokens
        updated["last_refresh"] = _utc_now_iso()
        return updated

    def _tokens(self) -> CodexTokens:
        tokens = self.payload.get("tokens")
        if tokens is None:
            raise ProviderError(f"Codex profile {self.name!r} is missing tokens.")
        return tokens


@dataclass(slots=True)
class QuotaWindow:
    used_percent: int | None
    resets_at: int | None
    duration_mins: int | None


@dataclass(slots=True)
class QuotaLimit:
    primary: QuotaWindow | None
    secondary: QuotaWindow | None


@dataclass(slots=True)
class QuotaSnapshot:
    default_limit: QuotaLimit | None
    updated_auth: CodexAuthFile


@dataclass(slots=True)
class Pace:
    delta_percent: float
    resets_in_seconds: float


@dataclass(slots=True)
class AccountScore:
    score: float
    rejected: bool


class CodexProfileStore:
    def __init__(
        self,
        accounts_dir: Path,
        auths_path: Path,
        selection_path: Path,
        ttl_seconds: int,
    ) -> None:
        self.accounts_dir = accounts_dir.expanduser().resolve()
        self.auths_path = auths_path.expanduser().resolve()
        self.selection_path = selection_path.expanduser().resolve()
        self.ttl_seconds = ttl_seconds
        self.lock_path = self.selection_path.with_suffix(
            self.selection_path.suffix + ".lock"
        )

    def fresh_credentials(self) -> OAuthCredentials:
        credentials, _profile_name = self.fresh_credentials_with_profile()
        return credentials

    def fresh_credentials_with_profile(self) -> tuple[OAuthCredentials, str]:
        with _credential_lock(self.lock_path, label="Codex profile"):
            profiles = self._read_profiles()
            profile = self._cached_profile(profiles)
            if profile is None:
                profile = self._select_best_profile(profiles)
                self._write_selection(profile.name)
            credentials = profile.credentials()
            if credentials.expires - int(time.time() * 1000) > 60_000:
                return credentials, profile.name
            refreshed = refresh_openai_codex_token(credentials)
            self._write_profile(profile.name, profile.with_credentials(refreshed))
            return refreshed, profile.name

    def _cached_profile(self, profiles: dict[str, CodexProfile]) -> CodexProfile | None:
        selection = self._read_selection()
        name = selection.get("selected_profile")
        selected_at = selection.get("selected_at")
        if name is None or selected_at is None:
            return None
        if time.time() - selected_at > self.ttl_seconds:
            return None
        return profiles.get(name)

    def _select_best_profile(self, profiles: dict[str, CodexProfile]) -> CodexProfile:
        from .quota import query_codex_quota, score_quota_snapshot

        best_profile: CodexProfile | None = None
        best_score = float("inf")
        failures: list[str] = []
        for profile in profiles.values():
            try:
                snapshot = query_codex_quota(profile.payload)
                self._write_profile(profile.name, snapshot.updated_auth)
                account_score = score_quota_snapshot(snapshot)
            except Exception as exc:  # noqa: BLE001 - one profile's quota failure is collected while other profiles are tried
                failures.append(f"{profile.name}: {exc}")
                continue
            if account_score.rejected:
                continue
            if account_score.score < best_score:
                best_profile = CodexProfile(profile.name, snapshot.updated_auth)
                best_score = account_score.score
        if best_profile is not None:
            return best_profile
        cached_name = self._read_selection().get("selected_profile")
        if cached_name is not None and cached_name in profiles:
            return profiles[cached_name]
        fallback_profile = self._first_locally_usable_profile(profiles)
        if fallback_profile is not None:
            return fallback_profile
        details = "; ".join(failures) if failures else "no profiles configured"
        raise ProviderError(f"No usable Codex profile found: {details}")

    def _first_locally_usable_profile(
        self, profiles: dict[str, CodexProfile]
    ) -> CodexProfile | None:
        for profile in profiles.values():
            try:
                credentials = profile.credentials()
            except Exception:  # noqa: BLE001 - an unreadable profile is skipped while searching for a fallback
                continue
            if credentials.expires - int(time.time() * 1000) > 60_000:
                return profile
        return None

    def _read_profiles(self) -> dict[str, CodexProfile]:
        profiles: dict[str, CodexProfile] = {}
        if not self.accounts_dir.exists():
            return profiles
        for path in sorted(self.accounts_dir.glob("*/auth.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                payload = _parse_codex_auth_file(raw, source=str(path))
            except (OSError, ValueError, ProviderError):
                continue
            if payload.get("tokens") is not None:
                profiles[path.parent.name] = CodexProfile(path.parent.name, payload)
        return profiles

    def _write_profile(self, name: str, payload: CodexAuthFile) -> None:
        account_path = self.accounts_dir / name / "auth.json"
        if account_path.exists() or self.accounts_dir.exists():
            write_private_json(account_path, payload)
            return
        profiles = json.loads(self.auths_path.read_text(encoding="utf-8"))
        if not is_json_dict(profiles):
            raise ProviderError(
                f"Codex auth profiles file {self.auths_path} is invalid."
            )
        profiles[name] = payload
        write_private_json(self.auths_path, profiles)

    def _read_selection(self) -> CodexSelection:
        if not self.selection_path.exists():
            return {}
        try:
            payload = json.loads(self.selection_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
        return _parse_codex_selection(payload)

    def _write_selection(self, profile_name: str) -> None:
        write_private_json(
            self.selection_path,
            {"selected_profile": profile_name, "selected_at": time.time()},
        )


class AuthStorage:
    def __init__(self, path: Path) -> None:
        self.path = path.expanduser().resolve()
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")

    def get_oauth(self, provider_id: str) -> OAuthCredentials | None:
        payload = self._read()
        raw = payload.get(provider_id)
        if not is_json_dict(raw):
            return None
        if raw.get("type") != "oauth":
            return None
        return OAuthCredentials.from_json(raw)

    def set_oauth(self, provider_id: str, credentials: OAuthCredentials) -> None:
        with _credential_lock(self.lock_path, label="auth"):
            self._write_provider(provider_id, credentials)

    def refresh_oauth_with_lock(
        self,
        provider_id: str,
        refresher: Callable[[OAuthCredentials], OAuthCredentials],
    ) -> OAuthCredentials:
        with _credential_lock(self.lock_path, label="auth"):
            current = self.get_oauth(provider_id)
            if current is None:
                current = login_openai_codex("yoke")
                self._write_provider(provider_id, current)
                return current
            if current.expires - int(time.time() * 1000) > 60_000:
                return current
            refreshed = refresher(current)
            self._write_provider(provider_id, refreshed)
            return refreshed

    def _write_provider(self, provider_id: str, credentials: OAuthCredentials) -> None:
        payload = self._read()
        payload[provider_id] = credentials.to_json()
        write_private_json(self.path, payload)

    def _read(self) -> dict[str, object]:
        if not self.path.exists():
            return {}
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ProviderError(
                f"Unable to parse Codex auth file {self.path}."
            ) from exc
        if not is_json_dict(payload):
            raise ProviderError(f"Codex auth file {self.path} is invalid.")
        return payload


@contextlib.contextmanager
def _credential_lock(path: Path, *, label: str) -> Generator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + 30
    handle: int | None = None
    while handle is None:
        try:
            handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise ProviderError(
                    f"Timed out waiting for {label} lock {path}."
                ) from None
            time.sleep(0.1)
    try:
        os.write(handle, str(os.getpid()).encode("ascii"))
        yield
    finally:
        os.close(handle)
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
