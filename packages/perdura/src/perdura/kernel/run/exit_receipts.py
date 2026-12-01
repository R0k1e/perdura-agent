"""Two independently delivered views of a committed Step exit."""

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.execution.execution_identity import (
    derive_step_report_message_id,
    derive_step_write_receipt_message_id,
)
from perdura.kernel.execution.step_report_body import STEP_REPORT, StepReport
from perdura.kernel.execution.step_write_receipt import (
    STEP_WRITE_RECEIPT,
    StepWriteReceipt,
)
from perdura.kernel.run.messages import STEP_EXIT_RECORDED, StepExitRecorded
from perdura.primitive.identities import RuntimeComponentId

EXIT_RECEIPT_FIELDS = {STEP_REPORT: "report", STEP_WRITE_RECEIPT: "write_receipt"}
_EXIT_RECEIPT_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("actor:context:run"),
)


def step_exit_receipt(anchor: Message, name: MessageName) -> Message | None:
    payload = anchor.data
    if anchor.meta.name != STEP_EXIT_RECORDED or not isinstance(
        payload, StepExitRecorded
    ):
        return None
    owner = {
        "context_id": payload.context_id,
        "run_id": payload.run_id,
        "step_id": payload.step_id,
    }
    if name == STEP_REPORT and payload.report is not None:
        identity = derive_step_report_message_id(anchor.meta.id)
        data = StepReport.model_validate(
            {
                **dict(payload.report),
                **owner,
                "handles_now_reachable": payload.first_reachable,
            }
        )
    elif name == STEP_WRITE_RECEIPT and payload.write_receipt is not None:
        identity = derive_step_write_receipt_message_id(anchor.meta.id)
        data = StepWriteReceipt.model_validate({**dict(payload.write_receipt), **owner})
    else:
        return None
    return Message(
        meta=anchor.meta.model_copy(
            update={
                "id": identity,
                "name": name,
                "source": _EXIT_RECEIPT_SOURCE,
                "caused_by": anchor.meta.id,
                "reply_to": None,
            }
        ),
        data=data,
    )
