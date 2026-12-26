"""A failed send is its Context's notice, not the ended execution's.

Each case ends a send that an earlier, already ended execution made, through
the Operation Command, and reads what the person's attention list holds: the
failure until an Inference of the Context claims the notice.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT
from helpers.outbound_sends import (
    SENDING_CONTEXT,
    SLACK_THREAD,
    requested_send,
    sending_context,
    sending_contexts,
)
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.app.directory_rows import directory_facts
from perdura.kernel.context.rows import INPUT, ContextTransaction
from perdura.kernel.delivery.models import DeliveryError
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    RecordOperation,
    RecordSyscallExecutionStarted,
)
from perdura.kernel.syscall.operation_rows import OPERATION_COMMANDS
from perdura.primitive.identities import MessageId, OccurredAt, RunId, StepId

_SENT = MessageId("message-report")
_NOTICE = MessageId("report-abandoned")


async def _failed_send(
    tmp_path: Path, *, native: bool, possibly_delivered: bool = False
):
    """A send an ended execution made, which the provider then refused.

    A send recorded before native execution names its Run and Step; a native
    one is its CodeRun's.
    """

    operation = requested_send("report", SENDING_CONTEXT, endpoint_id=SLACK_THREAD)
    host = await sending_contexts(
        tmp_path,
        sending_context(
            operation,
            text="Weekly report",
            code_run_id="r_weekly" if native else None,
            origin=None
            if native
            else CommunicationOrigin(
                context_id=CONTEXT, run_id=RunId("prior"), step_id=StepId("prior-step")
            ),
        ),
    )
    store = host.stores[SENDING_CONTEXT]
    await store.run(
        OPERATION_COMMANDS,
        RECORD_OPERATION,
        RecordOperation(
            operation_id=operation.operation_id,
            occurred_at=OccurredAt(7),
            started=RecordSyscallExecutionStarted(
                operation_id=operation.operation_id,
                message_id=MessageId("report-started"),
                occurred_at=OccurredAt(6),
            ),
            end=OperationEnd(
                outcome=OperationOutcome.OUTCOME_UNKNOWN
                if possibly_delivered
                else OperationOutcome.FAILED,
                error=DeliveryError(
                    category=DeliveryErrorCategory.PROVIDER_REJECTION,
                    detail="chat closed",
                    possibly_delivered=possibly_delivered,
                ).recorded(),
            ),
            end_message_id=_NOTICE,
        ),
        command_id="end-report",
    )
    return store


async def _alerts(store):
    return await store.read(
        lambda rows: directory_facts(rows, redact=lambda value: value).alerts
    )


async def _inputs(store) -> tuple[tuple[MessageId, bool], ...]:
    return tuple(
        (item.source_message_id, item.claimed_by is not None)
        for item in await store.read(lambda rows: rows.all(INPUT))
    )


@pytest.mark.anyio
async def test_a_failed_send_of_a_recorded_run_is_shown_to_the_person(
    tmp_path: Path,
) -> None:
    """A send a Run recorded before native execution made is no input of the
    Context, so nothing reads its failure: the person sees it."""

    store = await _failed_send(tmp_path, native=False)
    assert await _inputs(store) == ()

    (alert,) = await _alerts(store)
    assert (alert.message_id, alert.delivery_failed) == (_SENT, True)
    await store.log.close()


@pytest.mark.anyio
@pytest.mark.parametrize("possibly_delivered", [False, True])
async def test_the_person_reads_whether_an_unread_send_may_have_arrived(
    tmp_path: Path, possibly_delivered: bool
) -> None:
    store = await _failed_send(
        tmp_path, native=False, possibly_delivered=possibly_delivered
    )

    (alert,) = await _alerts(store)
    assert alert.possibly_delivered is possibly_delivered
    await store.log.close()


@pytest.mark.anyio
async def test_a_native_failed_send_is_shown_until_a_consumer_claims_it(
    tmp_path: Path,
) -> None:
    """The notice of code's send is the Context's input until it is read."""

    store = await _failed_send(tmp_path, native=True)
    assert await _inputs(store) == ((_NOTICE, False),)

    (alert,) = await _alerts(store)
    assert (alert.message_id, alert.delivery_failed) == (_SENT, True)

    def claim(tx: ContextTransaction) -> None:
        notice = tx.get(INPUT, str(_NOTICE))
        assert notice is not None
        reader = InputClaim(
            kind=InputClaimKind.INFERENCE, consumer_id="inference-reading-the-notice"
        )
        tx.put(notice.model_copy(update={"claimed_by": reader}))

    await store.step(claim)
    assert await _alerts(store) == ()
    await store.log.close()
