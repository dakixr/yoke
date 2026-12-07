"""JWT and persisted-token helpers for Codex authentication."""

from __future__ import annotations

import base64
import json
import time
from typing import NotRequired, TypedDict, TypeGuard

from yoke._json import is_json_dict
from yoke.ai.providers.base import ProviderError

from .catalog import JWT_CLAIM_PATH


def account_id_from_access_token(access_token: str) -> str:
    try:
        payload_segment = access_token.split(".")[1]
        padded = payload_segment + "=" * (-len(payload_segment) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
    except (IndexError, ValueError, json.JSONDecodeError) as exc:
        raise ProviderError("Unable to decode Codex access token.") from exc
    auth_claim = payload.get(JWT_CLAIM_PATH)
    if isinstance(auth_claim, dict):
        account_id = auth_claim.get("chatgpt_account_id")
        if isinstance(account_id, str) and account_id:
            return account_id
    raise ProviderError("Codex access token does not include a ChatGPT account id.")


class CodexTokens(TypedDict):
    """The ``tokens`` object of a Codex CLI ``auth.json`` profile."""

    access_token: NotRequired[object]
    refresh_token: NotRequired[object]
    account_id: NotRequired[object]


class CodexAuthFile(TypedDict):
    """A Codex CLI ``auth.json`` profile; unknown keys are kept on rewrite."""

    tokens: NotRequired[CodexTokens | None]
    last_refresh: NotRequired[object]


class CodexSelection(TypedDict):
    """The cached profile choice in the Codex selection file."""

    selected_profile: NotRequired[str]
    selected_at: NotRequired[float]


def _is_codex_auth_file(value: object) -> TypeGuard[CodexAuthFile]:
    if not is_json_dict(value):
        return False
    tokens = value.get("tokens")
    return tokens is None or is_json_dict(tokens)


def parse_codex_auth_file(raw: object, *, source: str) -> CodexAuthFile:
    """Narrow a decoded ``auth.json`` profile, keeping every key it holds."""
    if not _is_codex_auth_file(raw):
        raise ProviderError(f"Codex auth profile {source} is invalid.")
    return raw


def parse_codex_selection(raw: object) -> CodexSelection:
    """Read the valid fields of a decoded selection file; drop the rest."""
    selection: CodexSelection = {}
    if not is_json_dict(raw):
        return selection
    name = raw.get("selected_profile")
    if isinstance(name, str):
        selection["selected_profile"] = name
    selected_at = raw.get("selected_at")
    if isinstance(selected_at, int | float):
        selection["selected_at"] = float(selected_at)
    return selection


def required_str(value: object, key: str, profile_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ProviderError(f"Codex profile {profile_name!r} is missing tokens.{key}.")
    return value


def jwt_exp_millis(token: str) -> int:
    try:
        payload_segment = token.split(".")[1]
        padded = payload_segment + "=" * (-len(payload_segment) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
    except (IndexError, ValueError, json.JSONDecodeError) as exc:
        raise ProviderError("Unable to decode Codex access token expiry.") from exc
    expires = payload.get("exp")
    if not isinstance(expires, int | float):
        raise ProviderError("Codex access token does not include expiry metadata.")
    return int(float(expires) * 1000)


def utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
