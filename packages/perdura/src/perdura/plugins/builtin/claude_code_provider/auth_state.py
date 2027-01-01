"""Whether the token chain a Claude Code request uses can produce a token."""

from __future__ import annotations

from perdura.abi.plugin.provider import ProviderAuthState
from perdura.plugins.builtin.claude_code_provider.credentials import (
    resolve_claude_code_token,
)
from perdura.plugins.provider_http import subscription_auth_state

_MISSING_MESSAGE = (
    "Claude Code subscription auth is unavailable. Log in with the Claude CLI "
    "(`claude login`), set CLAUDE_CODE_OAUTH_TOKEN, or configure args.auth_file."
)


def claude_code_auth_state(auth_file: str | None) -> ProviderAuthState:
    return subscription_auth_state(
        resolve_claude_code_token, auth_file, missing=_MISSING_MESSAGE
    )


__all__ = ["claude_code_auth_state"]
