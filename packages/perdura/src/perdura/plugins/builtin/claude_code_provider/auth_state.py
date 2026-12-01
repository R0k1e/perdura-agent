"""Local Claude Code subscription auth probe.

Provider-owned readiness check the host calls through
``ProviderCapability.auth_state_resolver``. It reports whether the exact token
chain the request path uses (``resolve_claude_code_token``) can produce a token,
so READY/MISSING never diverges from what an actual request would see.
"""

from __future__ import annotations

from pathlib import Path

from perdura.abi.plugin.provider import (
    ProviderAuthReadiness,
    ProviderAuthState,
)
from perdura.plugins.builtin.claude_code_provider.credentials import (
    resolve_claude_code_token,
)

_MISSING_MESSAGE = (
    "Claude Code subscription auth is unavailable. Log in with the Claude CLI "
    "(`claude login`), set CLAUDE_CODE_OAUTH_TOKEN, or configure args.auth_file."
)


def claude_code_auth_state(auth_file: str | None) -> ProviderAuthState:
    configured_path = Path(auth_file).expanduser() if auth_file else None
    try:
        token = resolve_claude_code_token(configured_path)
    except RuntimeError as exc:
        # Boundary: a configured auth_file that cannot be read is a probe
        # failure, not a crash. Surface the reason to the diagnostics layer.
        return ProviderAuthState(
            readiness=ProviderAuthReadiness.MISSING, message=str(exc)
        )
    if token:
        return ProviderAuthState(readiness=ProviderAuthReadiness.READY)
    return ProviderAuthState(
        readiness=ProviderAuthReadiness.MISSING, message=_MISSING_MESSAGE
    )


__all__ = ["claude_code_auth_state"]
