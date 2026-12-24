"""A failed send is its Context's notice, not the ended execution's.

Each case commits `communication.delivery_abandoned` for a send an earlier,
already ended execution made, through the real Context projection, and reads
what the Dashboard lists for the person: the failure until an Inference or
CodeRun of the Context claims the notice.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from helpers.communication_state import with_messages
from helpers.context_definitions import context_message_registry
from helpers.dashboard_queries import StateReceipts, dashboard_queries
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    OTHER_RUN_ID,
    OTHER_STEP_ID,
    SOURCE,
    project_context_batch,
    state_with_prior_run,
)
from helpers.long_context_reads import call_context
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.notice.message import Message, MessageMeta
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_result_queries import ContextResultQueries
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
)
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.attention import mark_failed_send_notices
from perdura.kernel.delivery.messages import DELIVERY_ABANDONED, DeliveryAbandoned
from perdura.kernel.delivery.models import (
    DeliveryAbandonReason,
    DeliveryError,
    DeliveryPhase,
    DeliveryRecord,
    DeliveryState,
)
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.primitive.identities import (
    ChannelId,
    DeliveryId,
    MessageId,
    OccurredAt,
)

_SENT = MessageId("weekly-report")
_DELIVERY = DeliveryId("weekly-report-delivery")
_NOTICE = MessageId("weekly-report-abandoned")


def _sent_by_ended_execution(*, native: bool = False) -> ContextState:
    """A workspace whose ended execution sent a Message that then failed.

    A native workspace has no Run: its sends are its CodeRuns' own.
    """

    state = state_with_prior_run()
    if native:
        state = ContextState(record=state.record, communication=state.communication)
    posted = PostedCommunicationMessage(
        message_id=_SENT,
        channel_id=ChannelId("im-chat"),
        sender_endpoint_id=context_endpoint_id(CONTEXT_ID),
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="Weekly report"),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(1),
        origin=CommunicationOrigin(
            context_id=CONTEXT_ID, run_id=OTHER_RUN_ID, step_id=OTHER_STEP_ID
        ),
    )
    delivery = DeliveryRecord(
        delivery_id=_DELIVERY,
        message_id=_SENT,
        endpoint_id=context_endpoint_id(CONTEXT_ID),
        provider_target=ImDeliveryTarget(
            kind=DeliveryTargetKind.IM,
            provider="test-provider",
            chat_id="im-chat",
            profile_id=None,
            profile_owner=None,
            binding=HostControlDeliveryBinding(),
        ),
        phase=DeliveryPhase.RETRY_WAIT,
        completed_attempts=1,
        last_error=DeliveryError(
            category=DeliveryErrorCategory.PROVIDER_REJECTION, detail="chat closed"
        ),
    )
    if native:
        # A native send is its CodeRun's, and its outcome the CodeRun's input.
        posted = posted.model_copy(update={"code_run_id": "r_weekly", "origin": None})
    record = state.record.model_copy(update={"layer": AgentRole.WORKSPACE})
    return state.model_copy(
        update={
            "record": record,
            "communication": with_messages(
                state.communication, (*state.communication.all_messages(), posted)
            ),
            "delivery": DeliveryState(deliveries=(delivery,)),
            "runs": tuple(
                run.model_copy(
                    update={
                        "admitted_at": OccurredAt(0),
                        "admitted_message_id": MessageId(
                            f"{run.invocation.run_id}-admitted"
                        ),
                    }
                )
                for run in state.runs
            ),
        }
    )


def _abandon(state: ContextState) -> ContextState:
    notice = Message(
        meta=MessageMeta(
            id=_NOTICE, name=DELIVERY_ABANDONED, source=SOURCE, at=OccurredAt(7)
        ),
        data=DeliveryAbandoned(
            delivery_id=_DELIVERY,
            message_id=_SENT,
            reason=DeliveryAbandonReason.TERMINAL_FAILURE,
            error=DeliveryError(
                category=DeliveryErrorCategory.PROVIDER_REJECTION, detail="chat closed"
            ),
        ),
    )
    return project_context_batch(
        state, (notice,), definitions=context_message_registry()
    )


async def _alerts(state):
    class Reads(StateReceipts):
        async def directory(self, call):
            return SimpleNamespace(
                entries=(
                    SimpleNamespace(
                        intent=SimpleNamespace(context_id=state.record.context_id),
                        phase=ContextProvisioningPhase.READY,
                    ),
                )
            )

        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, owner):
            assert owner == state.record.context_id
            return state

        async def pending_requests(self, call, snapshot):
            return ()

    reads = Reads()
    queries = dashboard_queries(
        reads,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(reads, clock=lambda: OccurredAt(10)),
    )
    return (await queries.attention(call_context())).alerts


@pytest.mark.anyio
async def test_a_failed_send_of_a_recorded_run_is_shown_to_the_person() -> None:
    """A send a Run recorded before native execution made is no input of the
    Context, so nothing reads its failure: the person sees it."""

    failed = _abandon(_sent_by_ended_execution())
    assert state_inputs(failed) == ()

    (alert,) = await _alerts(failed)
    assert (alert.message_id, alert.delivery_failed) == (_SENT, True)


@pytest.mark.anyio
async def test_a_native_failed_send_is_shown_until_a_consumer_claims_it() -> None:
    """The notice of code's send is the Context's input until it is read."""

    failed = _abandon(_sent_by_ended_execution(native=True))
    assert state_inputs(failed) == ((_NOTICE, False),)

    (alert,) = await _alerts(failed)
    assert (alert.message_id, alert.delivery_failed) == (_SENT, True)

    notice = failed.inbox.live(_NOTICE)
    assert notice is not None
    claimed = mark_failed_send_notices(
        failed.model_copy(
            update={
                "inbox": failed.inbox.replaced(
                    {
                        _NOTICE: notice.model_copy(
                            update={
                                "claimed_by": InputClaim(
                                    kind=InputClaimKind.INFERENCE,
                                    consumer_id="inference-reading-the-notice",
                                )
                            }
                        )
                    }
                )
            }
        )
    )
    assert await _alerts(claimed) == ()


def state_inputs(state: ContextState) -> tuple[tuple[MessageId, bool], ...]:
    return tuple((item.message_id, item.claimed) for item in state.inbox.all_entries())
