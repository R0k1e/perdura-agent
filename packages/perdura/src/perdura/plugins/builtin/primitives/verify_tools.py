"""The root ``verify`` primitive.

One ``@builtin_tool(module="")`` tool, the same kind of primitive as ``man``,
``show``, and ``suspend``. A Step's ``await verify(label, fn, case)`` call is
a registered Tool invocation: it renders in the ``[Capabilities]`` catalog
from its own contract, resolves through ``man("verify")``, and is recorded
in the Step's tool-call audit trail.

``call_kind=ToolCallKind.LOCAL`` keeps the comparison in the sandbox
subprocess. The tool does not call the kernel and does not run a world call;
it only runs the function it was given. A passing call returns a
``ToolCallOutcome`` whose value and gist are the report and whose audit
receipt is a bounded ``VerifyPassReceipt``.
``verify.CheckFailed`` is not a Tool, so the bound primitive exposes it as an
attribute the Agent's ``except verify.CheckFailed`` can name.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.execution.verification import (
    VERIFY_DOC,
    VERIFY_SIGNATURE,
    CheckFailed,
    run_verify,
    verify_pass_receipt,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.definition import (
    Tool,
    ToolCallKind,
    ToolCallOutcome,
    ToolReturnKind,
    tool_contract,
)
from perdura.abi.tool.registration import builtin_tool
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolEffect,
    ToolGist,
    ToolTier,
)

_PURE_CONSTRUCTOR = CallableExecutionSpec(kind=CallableExecutionKind.PURE_CONSTRUCTOR)


@builtin_tool(module="")
class VerifyTool(Tool):
    """Compare one case by running the function the caller passed."""

    CheckFailed = CheckFailed

    contract = tool_contract(
        name="verify",
        execution=_PURE_CONSTRUCTOR,
        description=VERIFY_DOC,
        signature=VERIFY_SIGNATURE,
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        effect=ToolEffect.OBSERVE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        del ctx

    async def __call__(
        self,
        label: str,
        fn: Callable[..., object],
        case: Mapping[str, object],
    ) -> ToolCallOutcome:
        report = run_verify(label, fn, case)
        return ToolCallOutcome(
            return_value=report,
            gist=report,
            receipt_payload=verify_pass_receipt(report),
        )


__all__ = ["VerifyTool"]
