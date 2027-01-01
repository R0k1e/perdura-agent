"""Composition-root seam for invoking a tool call against the active sandbox
context (durable-execution seam).

Breaks kernel.task.handle_runtime -> infra.runtime.sandbox.bootstrap_builtins:
the kernel depends only on the ``ToolInvoker`` Protocol here, never on the
concrete ``invoke_visible_tool_async`` implementation. The sandbox subprocess
bootstrap (infra.runtime.sandbox.bootstrap_commands, the composition root for
that subprocess) binds the concrete function once via ``set_tool_invoker``,
mirroring ``perdura.abi.execution.current_context.set_sandbox_ctx``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from perdura.abi.execution.sandbox import ISandboxCtx


class ToolInvoker(Protocol):
    """Invoke one tool call against the active sandbox ctx, recording the
    tool-call frame and its outcome. Concrete implementation:
    ``invoke_visible_tool_async`` (infra.runtime.sandbox.bootstrap_builtins)."""

    async def __call__(
        self,
        ctx: ISandboxCtx,
        *,
        tool_name: str,
        signature: str,
        description: str,
        contract_payload: dict[str, str],
        fn: Callable[..., object],
        call_args: tuple[object, ...],
        call_kwargs: dict[str, object],
        doc_name: str | None = None,
        released_names: tuple[str, ...] = (),
    ) -> object: ...


_CURRENT_TOOL_INVOKER: ToolInvoker | None = None


def set_tool_invoker(invoker: ToolInvoker | None) -> None:
    """Inject the active tool invoker. Called once by sandbox bootstrap."""
    global _CURRENT_TOOL_INVOKER
    _CURRENT_TOOL_INVOKER = invoker


def get_tool_invoker() -> ToolInvoker:
    """Return the active tool invoker or raise outside a sandbox subprocess."""
    if _CURRENT_TOOL_INVOKER is None:
        raise RuntimeError(
            "get_tool_invoker(): no active tool invoker; "
            "handle method invoked outside sandbox subprocess"
        )
    return _CURRENT_TOOL_INVOKER


__all__ = ["ToolInvoker", "get_tool_invoker", "set_tool_invoker"]
