"""Refuse an in-Step wait and list only available continuation options."""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.execution.current_context import get_sandbox_ctx_optional
from perdura.abi.tool.documentation_snapshot import resolve_callable_contract


def _remedy() -> str:
    context = get_sandbox_ctx_optional()
    snapshot = None if context is None else context.tool_docs_snapshot
    options = ["await suspend(timeout=N)"]
    if snapshot is not None and "work" not in snapshot.withdrawn_modules:
        if resolve_callable_contract(snapshot, "WorkItemHandle.wait") is not None:
            options.append(
                "register item.wait(handle, timeout=N) on an active WorkItem and suspend"
            )
        if (
            resolve_callable_contract(snapshot, "events.subscribe") is not None
            and resolve_callable_contract(snapshot, "events.source.timer.after")
            is not None
        ):
            options.append("subscribe a timer")
    return (
        "A Step cannot wait. Asynchronous calls return Handles; use their "
        "result-reading methods to read ready results. To continue later: "
        + ", or ".join(options)
        + "."
    )


class NotAvailableInAStep(AttributeError):
    """A facade member the Agent may not use inside a Step.

    An ``AttributeError`` so ``hasattr`` and ``getattr(..., default)`` keep
    answering "absent" rather than raising.
    """

    def __init__(self, module: str, name: str) -> None:
        self.module = module
        self.member = name
        target = f"import {module}" if name == "import" else f"{module}.{name}"
        super().__init__(f"{target} is not available in a Step. {_remedy()}")

    @property
    def agent_sentence(self) -> str:
        return f"AttributeError: {self}"


def refusing_getattr(
    module: str, refused: Callable[[str], bool]
) -> Callable[[str], object]:
    """A module ``__getattr__`` that refuses the names ``refused`` selects.

    Any other missing name keeps the ordinary ``AttributeError``.
    """

    def __getattr__(name: str) -> object:
        if refused(name):
            raise NotAvailableInAStep(module, name)
        raise AttributeError(f"module {module!r} has no attribute {name!r}")

    return __getattr__


__all__ = ["NotAvailableInAStep", "refusing_getattr"]
