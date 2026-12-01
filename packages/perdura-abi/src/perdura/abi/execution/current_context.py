from __future__ import annotations

from perdura.abi.execution.sandbox import ISandboxCtx

_CURRENT_CTX: ISandboxCtx | None = None


def set_sandbox_ctx(ctx: ISandboxCtx | None) -> None:
    """Inject the active sandbox context. Called once by sandbox bootstrap."""
    global _CURRENT_CTX
    _CURRENT_CTX = ctx


def get_sandbox_ctx() -> ISandboxCtx:
    """Return the active sandbox context or raise outside a sandbox subprocess."""
    if _CURRENT_CTX is None:
        raise RuntimeError(
            "get_sandbox_ctx(): no active sandbox context; "
            "handle method called outside sandbox subprocess"
        )
    return _CURRENT_CTX


def get_sandbox_ctx_optional() -> ISandboxCtx | None:
    """Return the active sandbox context, or None outside a sandbox subprocess."""
    return _CURRENT_CTX


__all__ = ["get_sandbox_ctx", "get_sandbox_ctx_optional", "set_sandbox_ctx"]
