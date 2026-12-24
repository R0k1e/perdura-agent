"""A card shows from its sends whether it is on its way, arrived or failed."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, open_context_store
from helpers.conversation_rows import CHAT, code_call
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    MessageOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
)
from perdura.kernel.delivery.models import (
    DeliveryError,
    OutboundDelivery,
    ProviderReceipt,
)
from perdura.kernel.operation.outbound_rows import (
    MessageSend,
    SendState,
    sends_of_messages,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import MessageId, OccurredAt, OperationId

REFUSED = DeliveryError(
    category=DeliveryErrorCategory.PROVIDER_REJECTION, detail="the chat is closed"
)
CUT_OFF = DeliveryError(
    category=DeliveryErrorCategory.TIMEOUT,
    detail="the provider did not answer",
    possibly_delivered=True,
)
BUSY = DeliveryError(category=DeliveryErrorCategory.RATE_LIMITED, detail="too many")


def _send(
    message: str,
    *,
    recipient: str = "chat",
    outcome: OperationOutcome | None = None,
    error: DeliveryError | None = None,
) -> NativeOperationRecord:
    ended = outcome is not None
    operation_id = OperationId(f"send-{message}-{recipient}")
    return NativeOperationRecord(
        operation_id=operation_id,
        context_id=CONTEXT,
        run_id=None,
        origin=MessageOperationOrigin(message_id=MessageId(message)),
        request=SyscallRequest(
            name=SyscallName("message.deliver"),
            arguments={},
            result_authority=MessageAuthority.RUNTIME,
        ),
        request_message_id=MessageId(f"{operation_id}:requested"),
        requested_at=OccurredAt(1.0),
        deadline_at=None,
        phase=OperationPhase.SETTLED if ended else OperationPhase.REQUEST_COMMITTED,
        outcome=outcome,
        result=SyscallResult(
            value=ProviderReceipt(receipt_id=f"om_{message}").model_dump(mode="json")
        )
        if outcome is OperationOutcome.SUCCEEDED
        else None,
        error=SyscallError(
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode("delivery_failed"),
            developer=DeveloperDiagnostic(summary=error.detail),
            agent_sentence="The Message was not sent.",
            details=error.model_dump(mode="json"),
        )
        if ended and error is not None
        else None,
        terminal_message_id=MessageId(f"{operation_id}:settled") if ended else None,
        terminal_at=OccurredAt(2.0) if ended else None,
        host_handle_source_operation_id=None,
        delivery=OutboundDelivery(
            endpoint_id=CHAT,
            provider_target=ImDeliveryTarget(
                kind=DeliveryTargetKind.IM,
                provider="slack",
                chat_id=recipient,
                profile_id=None,
                profile_owner=None,
                binding=HostControlDeliveryBinding(),
            ),
            last_error=None if ended else error,
        ),
    )


@pytest.mark.anyio
async def test_one_question_answers_for_a_list_of_messages(tmp_path: Path) -> None:
    store = await open_context_store(
        tmp_path / "context.sqlite3",
        code_call("post", "message.post", {}),
        _send("waiting"),
        _send("tried", error=BUSY),
        _send("arrived", outcome=OperationOutcome.SUCCEEDED),
        _send("refused", outcome=OperationOutcome.FAILED, error=REFUSED),
        _send("cut-off", outcome=OperationOutcome.OUTCOME_UNKNOWN, error=CUT_OFF),
        _send("two", recipient="ada", outcome=OperationOutcome.SUCCEEDED),
        _send("two", recipient="bob"),
        _send("not-asked"),
    )
    asked = ("waiting", "tried", "arrived", "refused", "cut-off", "two", "shown")

    found = await store.read(
        lambda rows: sends_of_messages(rows, map(MessageId, asked))
    )

    def said(name: str, state: SendState, receipt: str = "", error=None, to="chat"):
        return MessageSend(state, OperationId(f"send-{name}-{to}"), receipt, error)

    assert found == {
        "waiting": (said("waiting", SendState.PENDING),),
        "tried": (said("tried", SendState.PENDING, error=BUSY),),
        "arrived": (said("arrived", SendState.SENT, "om_arrived"),),
        "refused": (said("refused", SendState.FAILED, error=REFUSED),),
        "cut-off": (said("cut-off", SendState.UNKNOWN, error=CUT_OFF),),
        "two": (
            said("two", SendState.SENT, "om_two", to="ada"),
            said("two", SendState.PENDING, to="bob"),
        ),
    }
