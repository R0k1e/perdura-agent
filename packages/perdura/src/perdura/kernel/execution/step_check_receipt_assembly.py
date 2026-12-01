"""Mint one Step's check receipt from the audit trail that Step already wrote.

Pure over the Command: the only input is
``RecordStepExit.execution.tool_calls``, the rows ``invoke_visible_tool_sync``
appended in the sandbox and ``exec_flow`` already carries across in the
exec result's own ``tool_calls`` field. No accumulated state is read, no
aggregate is written, and nothing new crosses the process boundary
(CHKRCPT-002).

A row is a passing check when it names `verify`, carries no error, and carries
a receipt object. A failing check raises, so its row carries an error and no
receipt, which is why a failure contributes no line while the passes of the
same Step survive (CHKRCPT-006).
"""

from __future__ import annotations

from perdura.abi.execution.verification import (
    VERIFY_TOOL_NAME,
    VerifyPassReceipt,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.tool.results import ToolCallRecord
from perdura.kernel.execution.execution_identity import (
    derive_step_check_receipt_message_id,
)
from perdura.kernel.execution.step_check_receipt import (
    MAX_CHECK_RECEIPT_LINES,
    STEP_CHECK_RECEIPT,
    StepCheckReceipt,
    check_receipt_line,
)
from perdura.kernel.run.commands import RecordStepExit, RunFail, RunReturn
from perdura.primitive.identities import RuntimeComponentId

_VERIFY_AUDIT_NAMES = frozenset({VERIFY_TOOL_NAME})


def step_check_receipt_messages(
    command: RecordStepExit,
) -> tuple[Message, ...]:
    """Zero or one `step.check_receipt` for one Step exit.

    The transition Messages are the ones this same decision already built, read
    through the rule the Step report beside it reads, so a Step whose Task ends
    mints neither item.
    """

    if isinstance(command.transition, (RunFail, RunReturn)):
        return ()
    execution = command.execution
    if execution is None:
        return ()
    receipts = tuple(
        receipt
        for call in execution.tool_calls
        for receipt in (_pass_receipt(call),)
        if receipt is not None
    )
    if not receipts:
        return ()
    lines = tuple(
        check_receipt_line(receipt) for receipt in receipts[:MAX_CHECK_RECEIPT_LINES]
    )
    return (
        Message(
            meta=MessageMeta(
                id=derive_step_check_receipt_message_id(command.message_id),
                name=STEP_CHECK_RECEIPT,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("actor:context:run"),
                ),
                at=command.occurred_at,
                caused_by=command.message_id,
            ),
            data=StepCheckReceipt(
                context_id=command.context_id,
                run_id=command.run_id,
                step_id=command.step_id,
                lines=lines,
                checks_not_listed=max(len(receipts) - MAX_CHECK_RECEIPT_LINES, 0),
            ),
        ),
    )


def _pass_receipt(call: ToolCallRecord) -> VerifyPassReceipt | None:
    if call.tool_name not in _VERIFY_AUDIT_NAMES or call.error is not None:
        return None
    result = call.result
    if not isinstance(result, dict):
        return None
    return VerifyPassReceipt.model_validate(result)


__all__ = ["step_check_receipt_messages"]
