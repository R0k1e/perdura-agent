"""What a Context runs, waits for and asks a person now, asked of its rows.

Every page that says so asks here: the directory, Home, progress and receipts.
"""

from __future__ import annotations

from typing import NamedTuple

from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.tool.communication_message import AWAIT_MESSAGE_REPLY
from perdura.contracts.dashboard.contexts import (
    DashboardCodeExecutionView,
    DashboardCodeWait,
    DashboardContextContinuationView,
    DashboardContextRequestView,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.events.projections import next_fire_at_for_subscription
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.reply_wait import waits_only_for_reply
from perdura.kernel.context.rows import (
    CODE_RUN_CLAIM,
    CODE_RUN_RECORD,
    OPERATION,
    SUBSCRIPTION,
    TURN,
    active_inference,
)
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import ContextId, OccurredAt, OperationId


class LiveInference(NamedTuple):
    """The Inference that has not ended, and when a model last answered it."""

    inference_id: OperationId
    answered_at: OccurredAt | None


class WorkNow(NamedTuple):
    live: LiveInference | None
    code: DashboardCodeExecutionView | None
    waits_only_for_reply: bool
    triggers: tuple[DashboardContextContinuationView, ...]


def work_now(rows: ContextRows) -> WorkNow:
    return WorkNow(
        live=_live_inference(rows),
        code=_code_execution(rows),
        waits_only_for_reply=waits_only_for_reply(rows),
        triggers=triggers(rows),
    )


def _live_inference(rows: RowReader) -> LiveInference | None:
    active = active_inference(rows)
    if active is None:
        return None
    inference_id = active.origin.operation_id
    last = rows.page(
        TURN,
        RowPage(lookup=("inference", str(inference_id)), limit=1, newest_first=True),
    )
    return LiveInference(inference_id, last[0][1].completed_at if last else None)


def _code_execution(rows: RowReader) -> DashboardCodeExecutionView | None:
    pending = rows.count(CODE_RUN_RECORD, "live", "1")
    if not pending:
        return None
    running = rows.all(CODE_RUN_CLAIM)
    return DashboardCodeExecutionView(
        active=bool(running),
        queued=pending - len(running),
        waits=tuple(
            sorted(
                {
                    wait
                    for claim in running
                    for operation in rows.where(OPERATION, "claim", str(claim.claim_id))
                    if operation.phase is OperationPhase.EXECUTING
                    and (wait := _code_wait(rows, operation)) is not None
                }
            )
        ),
    )


def _code_wait(
    rows: RowReader, operation: NativeOperationRecord
) -> DashboardCodeWait | None:
    """What a call that runs keeps its code waiting for, if it is a wait."""

    if operation.request.name == AWAIT_MESSAGE_REPLY:
        return DashboardCodeWait.REPLY
    if operation.request.name == "work.await_completion":
        return DashboardCodeWait.WORK_ITEM
    asked = operation.request.arguments
    if (
        operation.request.name != "operation.result.read"
        or not isinstance(asked, dict)
        or asked.get("settle_seconds") == 0
    ):
        return None
    target = rows.get(OPERATION, str(asked.get("operation_id")))
    return (
        DashboardCodeWait.DOWNLOAD
        if target is not None and target.request.name == "web.download"
        else DashboardCodeWait.OPERATION
    )


def triggers(rows: RowReader) -> tuple[DashboardContextContinuationView, ...]:
    """The rules that can start the Agent again, and when a timer next does."""

    return tuple(
        DashboardContextContinuationView(
            event_id=record.subscription.subscription_id,
            source_message_id=record.registered_message_id,
            source=record.subscription.source,
            next_fire_at=None
            if (
                at := next_fire_at_for_subscription(
                    rows, record.subscription.subscription_id
                )
            )
            is None
            else OccurredAt(at),
        )
        for record in sorted(
            rows.where(SUBSCRIPTION, "live", "1"),
            key=lambda record: str(record.subscription.subscription_id),
        )
    )


def request_views(
    context_id: ContextId, cards: tuple[PostedCommunicationMessage, ...]
) -> tuple[DashboardContextRequestView, ...]:
    """These cards, all of which wait for the person, as pages state them."""

    views: list[DashboardContextRequestView] = []
    for card in cards:
        if not isinstance(content := card.content, InteractionRequestContent):
            raise ValueError("Attention request is not an interaction")
        request = content.request
        approval = isinstance(request, ApprovalRequest)
        views.append(
            DashboardContextRequestView(
                context_id=context_id,
                channel_id=card.channel_id,
                message_id=card.message_id,
                title=request.title,
                description="\n".join(item.reason for item in request.permissions)
                if approval
                else request.body,
                permissions=request.permissions if approval else (),
                asked_at=card.occurred_at,
            )
        )
    return tuple(views)


__all__ = [
    "LiveInference",
    "WorkNow",
    "request_views",
    "triggers",
    "work_now",
]
