"""What the directory, Home and the pages beside them show of one Context.

Each function is one question to the rows of a Context: it reads the rows its
page shows, all at one position.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import NamedTuple

from perdura.abi.context import ContextLifecycle
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.code_run_facts import require_code_run
from perdura.app.context_receipt_period import ReceiptPeriodFacts
from perdura.app.context_result_queries import DeliveredResults, delivered_results
from perdura.app.context_work_now import (
    LiveInference,
    WorkNow,
    request_views,
    work_now,
)
from perdura.app.inference_views import (
    Redact,
    ShownInference,
    shown_inferences,
)
from perdura.app.receipt_rows import message_start, receipt_outcome
from perdura.app.work_item_views import work_item_view
from perdura.contracts.dashboard.contexts import (
    DashboardContextAlertView,
    DashboardContextPlanCountsView,
    DashboardContextProgressView,
    DashboardResponsibleBindingView,
    DashboardUnreadLocationView,
)
from perdura.contracts.dashboard.receipts import DashboardReceiptOutcome
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.kernel.communication.channel_reads import (
    last_unread,
    shown_channels,
    unread_alerts,
    unread_messages,
)
from perdura.kernel.communication.channel_rows import endpoint_row
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.pending_requests import dashboard_endpoints
from perdura.kernel.context.code_run_state import InferencePhase, inference_public_id
from perdura.kernel.context.events.projections import next_agent_timer_fire_at
from perdura.kernel.context.failed_inference import failed_inference
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.now import CONTEXT_NOW_KINDS, ContextNow, context_now
from perdura.kernel.context.reads import ContextRows, StandingQuestion
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    ENDPOINT,
    INFERENCE,
    INPUT,
    MESSAGE,
    OPERATION,
    RESULT_VERSION,
    SUBSCRIPTION,
    WORK_ITEM,
    last_inference,
    latest,
)
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase
from perdura.kernel.delivery.send_rows import unread_failed_sends
from perdura.kernel.delivery.sends import Send
from perdura.kernel.execution.agent_projection import message_preview
from perdura.kernel.messaging.rows import RowPage, RowReader, RowSet
from perdura.primitive.identities import OccurredAt, WorkItemId


class UnreadMessages(NamedTuple):
    count: int
    first: DashboardUnreadLocationView | None
    latest_excerpt: str | None


class DirectoryFacts(NamedTuple):
    """One Context as its directory row and the attention list state it."""

    now: ContextNow
    responsible: DashboardResponsibleBindingView | None
    work: WorkNow
    unread: UnreadMessages
    alerts: tuple[DashboardContextAlertView, ...]
    latest_inference: ShownInference | None
    # Whether that Inference failed and nothing else will replace it.
    needs_attention: bool
    open_items: int
    delivered: DeliveredResults
    next_timer_fire_at: OccurredAt | None
    latest_activity_at: OccurredAt | None


# What a directory row asks of its Context whatever the Context did.
_DIRECTORY_ROWS = RowSet(
    kinds=(*CONTEXT_NOW_KINDS, ENDPOINT),
    lookups=(
        *((kind, *kind.unfinished) for kind in (INFERENCE, SUBSCRIPTION)),
        *((kind, *kind.unfinished) for kind in (CODE_RUN_RECORD, WORK_ITEM)),
        (WORK_ITEM, "result", "1"),
        (RESULT_VERSION, "current", "1"),
        (INPUT, "unclaimed", "1"),
        (OPERATION, "failed_unread", "1"),
    ),
)


@StandingQuestion
def directory_facts(rows: ContextRows) -> DirectoryFacts:
    rows.read_ahead(_DIRECTORY_ROWS)
    last = last_inference(rows)
    shown = None if last is None or last.lifecycle is None else last
    return DirectoryFacts(
        now=context_now(rows),
        responsible=responsible(rows),
        work=work_now(rows),
        unread=_unread(rows),
        alerts=_alerts(rows),
        latest_inference=None if shown is None else shown_inferences(rows, (shown,))[0],
        needs_attention=failed_inference(rows) is not None,
        open_items=rows.count(WORK_ITEM, *WORK_ITEM.unfinished),
        delivered=delivered_results(rows),
        next_timer_fire_at=next_agent_timer_fire_at(rows),
        latest_activity_at=_latest_activity_at(rows),
    )


class DirectoryRow(NamedTuple):
    """The facts of a directory row, and when the log says the Context opened."""

    facts: DirectoryFacts
    opened_at: OccurredAt | None


@StandingQuestion
def directory_row(rows: ContextRows) -> DirectoryRow:
    return DirectoryRow(directory_facts(rows), rows.opened_at)


class ContextFace(NamedTuple):
    """Who a Context is, who speaks for it and since when."""

    now: ContextNow
    responsible: DashboardResponsibleBindingView | None
    opened_at: OccurredAt | None


@StandingQuestion
def context_face(rows: ContextRows) -> ContextFace:
    return ContextFace(context_now(rows), responsible(rows), rows.opened_at)


def responsible(rows: ContextRows) -> DashboardResponsibleBindingView | None:
    """The endpoint that speaks for a Context, once it has opened."""

    owner = rows.context.responsible_endpoint_id
    if owner is None:
        return None
    endpoint = endpoint_row(rows, owner).endpoint
    descriptor = endpoint.descriptor
    if not isinstance(descriptor, ContextEndpointDescriptor):
        raise ValueError("Context responsible endpoint has another descriptor kind")
    return DashboardResponsibleBindingView(
        endpoint_id=endpoint.endpoint_id,
        display_name=descriptor.display_name,
        role=descriptor.role,
        driver=descriptor.driver,
    )


def _unread(rows: ContextRows) -> UnreadMessages:
    readers = dashboard_endpoints(rows)
    unread = {
        channel_id: found
        for channel_id in shown_channels(rows)
        if (found := unread_messages(rows, channel_id, readers)).count
    }
    first = min(
        (found.first for found in unread.values() if found.first is not None),
        default=None,
    )
    last = max(
        (
            newest
            for channel_id in unread
            if (newest := last_unread(rows, channel_id, readers)) is not None
        ),
        default=None,
    )
    return UnreadMessages(
        sum(found.count for found in unread.values()),
        None
        if first is None
        else DashboardUnreadLocationView(
            channel_id=first[1].channel_id, message_id=first[1].message_id
        ),
        None if last is None else message_start(last[1]),
    )


def failed_owner_alerts(rows: ContextRows) -> tuple[DashboardContextAlertView, ...]:
    return _alerts(rows, owner_available=False)


def _alerts(
    rows: ContextRows, *, owner_available: bool = True
) -> tuple[DashboardContextAlertView, ...]:
    def alert(
        message: PostedCommunicationMessage,
        at: OccurredAt,
        *,
        failed: Send | None = None,
    ) -> DashboardContextAlertView:
        return DashboardContextAlertView(
            context_id=rows.context.context_id,
            channel_id=message.channel_id,
            message_id=message.message_id,
            excerpt=message_preview(rows, message),
            occurred_at=at,
            delivery_failed=failed is not None,
            possibly_delivered=failed is not None
            and failed.error is not None
            and failed.error.possibly_delivered,
        )

    return (
        *(
            alert(message, message.occurred_at)
            for message in (
                unread_alerts(rows, dashboard_endpoints(rows))
                if owner_available
                else ()
            )
        ),
        *(
            alert(message, send.operation.terminal_at, failed=send)
            for send in unread_failed_sends(rows, owner_available=owner_available)
            if send.operation.terminal_at is not None
            and (message := rows.get(MESSAGE, str(send.message_id))) is not None
        ),
    )


def _latest_activity_at(rows: RowReader) -> OccurredAt | None:
    """When code of this Context last ended, or started waiting to run."""

    settled = latest(rows, CODE_RUN_SETTLEMENT)
    record = (
        None
        if settled is None
        else rows.get(CODE_RUN_RECORD, str(settled.claim.code_run_id))
    )
    return max(
        (
            at
            for at in (
                None if record is None else record.settled_at,
                *(
                    live.submitted_at
                    for live in rows.where(CODE_RUN_RECORD, *CODE_RUN_RECORD.unfinished)
                ),
            )
            if at is not None
        ),
        default=None,
    )


class HomeFacts(NamedTuple):
    """What Home adds up of one Context, and any open work it runs or waits on."""

    period: ReceiptPeriodFacts
    updated_at: OccurredAt | None
    under_way: WorkItemRecord | None


class HomeChildFacts(NamedTuple):
    """What Home asks of a child Context: live work only when it is open."""

    record: ContextMetadata
    opened_at: OccurredAt | None
    home: HomeFacts
    latest_activity_at: OccurredAt | None
    work: WorkNow | None


@StandingQuestion
def home_child_facts(rows: ContextRows) -> HomeChildFacts:
    record = rows.context
    return HomeChildFacts(
        record=record,
        opened_at=rows.opened_at,
        home=home_facts(rows),
        latest_activity_at=_latest_activity_at(rows),
        work=work_now(rows) if record.lifecycle is ContextLifecycle.OPEN else None,
    )


@StandingQuestion
def home_facts(rows: ContextRows) -> HomeFacts:
    period = ReceiptPeriodFacts.of(rows)
    last = latest(rows, MESSAGE)
    return HomeFacts(
        period=period,
        updated_at=max(
            (
                at
                for at in (
                    rows.context.control_occurred_at,
                    None if last is None else last.occurred_at,
                    None
                    if period.latest_recorded_at is None
                    else OccurredAt(period.latest_recorded_at),
                )
                if at is not None
            ),
            default=None,
        ),
        under_way=next(
            (
                item
                for item in rows.where(WORK_ITEM, *WORK_ITEM.unfinished)
                if receipt_outcome(
                    rows, item, _latest_served(rows, period, item.work_item_id), 0
                )
                in (DashboardReceiptOutcome.RUNNING, DashboardReceiptOutcome.WAITING)
            ),
            None,
        )
        if rows.context.lifecycle is ContextLifecycle.OPEN
        else None,
    )


def _latest_served(
    rows: RowReader, period: ReceiptPeriodFacts, item_id: WorkItemId
) -> CodeRunFact | None:
    """The newest CodeRun that served an item."""

    bounds = period.work_code_run_bounds.get(item_id)
    return None if bounds is None else require_code_run(rows, bounds[1])


def progress(
    rows: ContextRows,
    *,
    cards: tuple[PostedCommunicationMessage, ...],
    observed_at: OccurredAt,
) -> Callable[[Redact], tuple[DashboardContextProgressView, LiveInference | None]]:
    context, position = rows.context, rows.position
    context_id = context.context_id
    items = rows.all(WORK_ITEM)
    now = work_now(rows)
    failed = failed_inference(rows)
    # The newest Inference of each phase, and the one that ended last.
    shown = {
        str(admission.origin.operation_id): (number, admission)
        for phase in InferencePhase
        for number, admission in rows.sound(
            INFERENCE,
            RowPage(lookup=("phase", phase.value), limit=1, newest_first=True),
        )
    }
    ended = rows.greatest(INFERENCE, "settled")
    if ended is not None:
        identity = str(ended.origin.operation_id)
        shown[identity] = rows.number(INFERENCE, identity) or 0, ended
    newest_first = sorted(shown.values(), key=lambda item: item[0], reverse=True)
    inferences = shown_inferences(rows, (admission for _, admission in newest_first))
    work_items = tuple(work_item_view(rows, item) for item in items)
    return lambda redact: (
        DashboardContextProgressView(
            context_id=context_id,
            cursor=encode_message_log_cursor(position),
            observed_at=observed_at,
            work_items=work_items,
            plan_counts=DashboardContextPlanCountsView(
                total=len(items),
                completed=sum(item.phase is WorkPhase.COMPLETED for item in items),
            )
            if items
            else None,
            pending_requests=request_views(context_id, cards),
            inferences=tuple(inference.summary(redact) for inference in inferences),
            attention_inference_id=None
            if failed is None
            else inference_public_id(failed.origin),
            waits_only_for_reply=now.waits_only_for_reply,
            code_execution=now.code,
            continuation_conditions=now.triggers,
            paused=context.paused,
            provider_retry=None,
        ),
        now.live,
    )


__all__ = [
    "ContextFace",
    "DirectoryFacts",
    "DirectoryRow",
    "HomeChildFacts",
    "HomeFacts",
    "context_face",
    "directory_facts",
    "directory_row",
    "home_child_facts",
    "home_facts",
    "progress",
    "responsible",
]
