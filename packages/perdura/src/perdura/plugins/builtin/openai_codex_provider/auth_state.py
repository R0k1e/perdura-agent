"""Local Codex subscription auth probe.

Provider-owned readiness check the host calls through
``ProviderCapability.auth_state_resolver`` so the diagnostics layer never hard-
codes Codex auth-file knowledge. It reports whether the exact token chain the
request path uses (``resolve_codex_credentials``) can produce a token.
"""

from __future__ import annotations

from pathlib import Path

from perdura.abi.plugin.provider import (
    ProviderAuthReadiness,
    ProviderAuthState,
)
from perdura.plugins.builtin.openai_codex_provider.credentials import (
    resolve_codex_credentials,
)

_MISSING_MESSAGE = (
    "Codex subscription auth is unavailable. Run `codex login`, set "
    "CODEX_ACCESS_TOKEN, or provide a valid auth file."
)


def codex_auth_state(auth_file: str | None) -> ProviderAuthState:
    configured_path = Path(auth_file).expanduser() if auth_file else None
    try:
        token = resolve_codex_credentials(configured_path).access_token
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


__all__ = ["codex_auth_state"]
