"""Codex access-token resolution.

Single authority for reading Codex access tokens and account ids from the CLI
login state / auth file. The helpers take no ModelConfig dependency; the
provider service layers its own model-config auth-file override on top.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path

from perdura.plugins.provider_http import read_replacement_credentials
from pydantic import BaseModel, ConfigDict, Field

OPENAI_CODEX_AUTH_ENV_VAR = "CODEX_ACCESS_TOKEN"  # pragma: allowlist secret
CODEX_HOME_ENV = "CODEX_HOME"

OPENAI_CODEX_RESPONSES_BASE_URL = "https://chatgpt.com/backend-api/codex"


class CodexCredentials(BaseModel):
    """One immutable reading of the request's selected login state."""

    model_config = ConfigDict(frozen=True)

    access_token: str | None = Field(default=None, repr=False)
    account_id: str | None = Field(default=None, repr=False)


def resolve_codex_api_base(api_base: str | None) -> str:
    """The single Codex request base URL.

    ``ProviderModelConfig.api_base`` -- the typed, CLI-exposed field written by
    ``perdura provider set --api-base ...`` -- is the only source read here.
    There is no ``args.get("base_url", ...)`` fallback: that untyped shadow key
    was never populated by any CLI flag, so a configured ``api_base`` used to
    be silently ignored in favor of the hardcoded default below. Search and
    ``complete()`` both call this function so the two requests cannot drift.
    """
    if api_base:
        return api_base
    return OPENAI_CODEX_RESPONSES_BASE_URL


def default_codex_auth_file() -> Path:
    """Default Codex CLI auth file path (CODEX_HOME override, else ~/.codex/auth.json)."""
    codex_home = os.environ.get(CODEX_HOME_ENV, "").strip()
    if codex_home:
        return Path(codex_home).expanduser() / "auth.json"
    return Path.home() / ".codex" / "auth.json"


def read_codex_access_token_from_payload(payload: dict[str, object]) -> str | None:
    tokens = payload.get("tokens")
    if not isinstance(tokens, dict):
        return None
    token = {str(key): value for key, value in tokens.items()}.get("access_token")
    if isinstance(token, str) and token.strip():
        return token.strip()
    return None


def read_codex_account_id_from_payload(payload: dict[str, object]) -> str | None:
    tokens = payload.get("tokens")
    if not isinstance(tokens, dict):
        return None
    account_id = {str(key): value for key, value in tokens.items()}.get("account_id")
    if isinstance(account_id, str) and account_id.strip():
        return account_id.strip()
    return None


def read_codex_auth_payload(auth_file: Path) -> dict[str, object]:
    """Read and validate the Codex auth JSON object (raises with 3-part context)."""
    try:
        raw_text = auth_file.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise RuntimeError(
            "Codex subscription auth file was not found: "
            f"path={auth_file}. Run `codex login` or set {OPENAI_CODEX_AUTH_ENV_VAR}."
        ) from exc
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            "Codex subscription auth file is invalid JSON: "
            f"path={auth_file} line={exc.lineno} column={exc.colno}"
        ) from exc
    if not isinstance(payload, dict):
        raise RuntimeError(
            f"Codex subscription auth file must contain a JSON object: path={auth_file}"
        )
    return payload


def read_codex_cli_login_state() -> tuple[str | None, str | None]:
    """Auto-discover (access_token, account_id) from the default Codex auth file.

    File-based only: codex writes ~/.codex/auth.json by default. Keyring storage
    mode is an explicit opt-in owned by the codex CLI and is not read here.
    """
    auth_file = default_codex_auth_file()
    try:
        raw_text = auth_file.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return (None, None)
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError:
        return (None, None)
    if not isinstance(payload, dict):
        return (None, None)
    return (
        read_codex_access_token_from_payload(payload),
        read_codex_account_id_from_payload(payload),
    )


def resolve_codex_credentials(auth_file: Path | None = None) -> CodexCredentials:
    """Read token and account together, with the published environment override."""
    env_token = os.environ.get(OPENAI_CODEX_AUTH_ENV_VAR, "").strip()
    if auth_file is not None:
        try:
            payload = read_codex_auth_payload(auth_file)
        except (RuntimeError, OSError):
            if not env_token:
                raise
            return CodexCredentials(access_token=env_token)
        access_token = read_codex_access_token_from_payload(payload)
        if not access_token and not env_token:
            raise RuntimeError("Codex subscription auth file has no access token")
        account_id = read_codex_account_id_from_payload(payload)
    else:
        access_token, account_id = read_codex_cli_login_state()
    return CodexCredentials(
        access_token=env_token or access_token, account_id=account_id
    )


def codex_request_credentials(
    access_token: str, account_id: str | None
) -> tuple[str, ...]:
    """What a Codex request carries that an Agent must never be shown.

    The one statement of it for this adapter: a Responses request, for
    inference or for search, authenticates with its bearer token and names
    its account in a header. Every error built for such a request masks
    exactly these.
    """

    return tuple(value for value in (access_token, account_id) if value)


def read_replacement_codex_credentials(
    resolve: Callable[[], CodexCredentials], rejected_token: str
) -> CodexCredentials | None:
    """Reread the selected Codex token and its corresponding account together."""
    renewed = read_replacement_credentials(
        resolve, rejected_token, access_token=lambda login: login.access_token
    )
    return renewed


__all__ = [
    "OPENAI_CODEX_AUTH_ENV_VAR",
    "OPENAI_CODEX_RESPONSES_BASE_URL",
    "CodexCredentials",
    "codex_request_credentials",
    "default_codex_auth_file",
    "read_codex_access_token_from_payload",
    "read_codex_account_id_from_payload",
    "read_codex_auth_payload",
    "read_codex_cli_login_state",
    "read_replacement_codex_credentials",
    "resolve_codex_api_base",
    "resolve_codex_credentials",
]
