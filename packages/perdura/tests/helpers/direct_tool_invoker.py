"""Direct ToolInvoker used by public provider behavior tests."""

from __future__ import annotations

import inspect
from collections.abc import Callable

from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.execution.tool_invocation import ToolInvoker
from perdura.abi.tool.definition import ToolCallOutcome, returned_value


class DirectToolInvoker:
    """Invoke a provider callable without sandbox bookkeeping."""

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
    ) -> object:
        del ctx, tool_name, signature, description, contract_payload, doc_name
        result = fn(*call_args, **call_kwargs)
        if inspect.isawaitable(result):
            return returned_value(await result)
        return returned_value(result)


class OutcomeRecordingToolInvoker(DirectToolInvoker):
    """A direct invoker that also keeps what each callable authored for its row.

    ``gists`` holds, per call in order, the gist the invocation boundary would
    report: the authored gist of a ``ToolCallOutcome``, or the plain result of
    a callable that declared its value to be its gist.
    """

    def __init__(self) -> None:
        self.gists: list[object] = []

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
    ) -> object:
        del ctx, tool_name, signature, description, contract_payload, doc_name
        result = fn(*call_args, **call_kwargs)
        settled = await result if inspect.isawaitable(result) else result
        self.gists.append(
            settled.gist if isinstance(settled, ToolCallOutcome) else settled
        )
        return returned_value(settled)


def direct_tool_invoker() -> ToolInvoker:
    return DirectToolInvoker()


__all__ = [
    "DirectToolInvoker",
    "OutcomeRecordingToolInvoker",
    "direct_tool_invoker",
]
