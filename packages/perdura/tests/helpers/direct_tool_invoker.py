"""Direct ToolInvoker used by public provider behavior tests."""

from __future__ import annotations

import inspect
from collections.abc import Callable

from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.execution.tool_invocation import ToolInvoker
from perdura.abi.tool.definition import ToolCallOutcome, returned_value


class DirectToolInvoker:
    """Invoke a provider callable without sandbox bookkeeping.

    The sandbox's own invoker needs the bookkeeping context of a running
    sandbox. This one names only the arguments it uses.
    """

    async def __call__(
        self,
        ctx: ISandboxCtx,
        *,
        fn: Callable[..., object],
        call_args: tuple[object, ...],
        call_kwargs: dict[str, object],
        **stated: object,
    ) -> object:
        del ctx, stated
        result = fn(*call_args, **call_kwargs)
        settled = await result if inspect.isawaitable(result) else result
        self.settled(settled)
        return returned_value(settled)

    def settled(self, value: object) -> None:
        """See what one call authored, before its plain value is returned."""


class OutcomeRecordingToolInvoker(DirectToolInvoker):
    """A direct invoker that also keeps what each callable authored for its row.

    ``gists`` holds, per call in order, the gist the invocation boundary would
    report: the authored gist of a ``ToolCallOutcome``, or the plain result of
    a callable that declared its value to be its gist.
    """

    def __init__(self) -> None:
        self.gists: list[object] = []

    def settled(self, value: object) -> None:
        self.gists.append(value.gist if isinstance(value, ToolCallOutcome) else value)


def direct_tool_invoker() -> ToolInvoker:
    return DirectToolInvoker()


__all__ = [
    "DirectToolInvoker",
    "OutcomeRecordingToolInvoker",
    "direct_tool_invoker",
]
