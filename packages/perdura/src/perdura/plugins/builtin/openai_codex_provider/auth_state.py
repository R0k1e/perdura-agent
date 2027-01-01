"""Whether the token chain a Codex request uses can produce a token."""

from __future__ import annotations

from perdura.abi.plugin.provider import ProviderAuthState
from perdura.plugins.builtin.openai_codex_provider.credentials import (
    resolve_codex_credentials,
)
from perdura.plugins.provider_http import subscription_auth_state

_MISSING_MESSAGE = (
    "Codex subscription auth is unavailable. Run `codex login`, set "
    "CODEX_ACCESS_TOKEN, or provide a valid auth file."
)


def codex_auth_state(auth_file: str | None) -> ProviderAuthState:
    return subscription_auth_state(
        lambda path: resolve_codex_credentials(path).access_token,
        auth_file,
        missing=_MISSING_MESSAGE,
    )


__all__ = ["codex_auth_state"]
