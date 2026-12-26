"""The receipts of one Context: what its work took, delivered and still asks.

One question reads them all at one position. What the rows cannot say, such as
when the log opened the Context or whom Personal opened it for, comes with it.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cached_property
from math import inf
from typing import NamedTuple

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.run_owned_operations import EventOperation
from perdura.abi.execution.syscall import CodeRunOperationOrigin
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.events import EventSubscriptionOrigin
from perdura.abi.tool.availability import AgentRole
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.code_run_facts import (
    code_run_figures,
    require_code_run,
)
from perdura.app.context_receipt_period import ReceiptPeriodFacts, spend_fields
from perdura.app.context_receipt_projection import ReceiptCodeRunIndex
from perdura.app.context_result_queries import published_result_view
from perdura.app.context_work_now import request_views, triggers
from perdura.app.inference_views import Redact, inference_summaries
from perdura.app.receipt_sums import ReceiptMeasures
from perdura.contracts.dashboard.contexts import (
    DashboardContextResultView,
    DashboardContextSummaryView,
    DashboardContextWorkPhase,
    DashboardOriginatingRequestView,
)
from perdura.contracts.dashboard.inferences import DashboardInferenceSummaryView
from perdura.contracts.dashboard.receipts import (
    DashboardReceiptOutcome,
    DashboardReceiptRow,
    DashboardWorkspaceReceipts,
)
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.kernel.communication.deliveries import delivered_messages
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.models import (
    MessageAddressing,
    PostedCommunicationMessage,
    TextMessageContent,
    resolve_endpoint_authority,
)
from perdura.kernel.context.code_run_state import (
    CodeRunFigures,
    InferencePhase,
    TurnFigures,
    code_run_public_execution_id,
    inference_public_id,
    inference_turn_public_id,
)
from perdura.kernel.context.display_title import context_display_title
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.events.models import EventFired
from perdura.kernel.context.events.subscription_reads import sound_subscription
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.reply_wait import rests_on_events
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    ENDPOINT,
    INFERENCE,
    MESSAGE,
    OPERATION,
    RESOURCE,
    RESULT_PUBLICATION,
    RESULT_VERSION,
    TURN,
    WORK_ITEM,
    active_inference,
    shown_inference,
)
from perdura.kernel.context.work.end_rows import current_end
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkPhase,
    WorkWaitKind,
)
from perdura.kernel.execution.agent_projection import message_preview_text
from perdura.kernel.execution.usage import JobSpend, ModelPrices, UsageTally
from perdura.kernel.inbox.claims import goal_revision, sound_input
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import (
    EndpointId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SubscriptionId,
    WorkItemId,
)

NO_SPEND = UsageTally().spend()


class ReceiptGround(NamedTuple):
    """What a receipt states that the rows of its Context do not hold."""

    now: OccurredAt
    prices: ModelPrices
    created_at: OccurredAt | None
    originating_requests: tuple[DashboardOriginatingRequestView, ...]
    # Whether an Agent's call, not a person, created this Context.
    agent_opened: bool
    # The cards that still wait for the person.
    pending: tuple[PostedCommunicationMessage, ...]


class Card(NamedTuple):
    """One question the Agent asked the person, and the answer if there is one."""

    message: PostedCommunicationMessage
    response: PostedCommunicationMessage | None

    def waited(self, pending: frozenset[MessageId], end: float) -> float | None:
        """Until when it waited; None for one that ended without an answer."""

        if self.response is not None:
            return min(end, self.response.occurred_at)
        return end if self.message.message_id in pending else None

    @property
    def latest(self) -> PostedCommunicationMessage:
        return self.response or self.message


@dataclass(frozen=True)
class ReceiptDirectory:
    prices: ModelPrices
    period: ReceiptPeriodFacts
    view: DashboardWorkspaceReceipts
    opening_item: WorkItemId | None
    by_item: dict[WorkItemId, DashboardReceiptRow]
    # The Messages and results of each item's record, beside its WorkItem facts.
    evidence: dict[WorkItemId, tuple[MessageId, ...]]
    # The facts whose newest log position is the version of the item's receipt.
    versioned_by: dict[WorkItemId, tuple[MessageId, ...]]
    event_times: tuple[tuple[OccurredAt, WorkItemId], ...]
    open_items: tuple[WorkItemId, ...]

    def measures(self, item_id: WorkItemId) -> ReceiptMeasures | None:
        """What the CodeRuns of an item took; the opening one owns them all."""

        if item_id == self.opening_item:
            return self.period.measures
        return self.period.work_measures.get(item_id)


def person_endpoints(rows: RowReader) -> frozenset[EndpointId]:
    """The endpoints through which a person writes to this Context."""

    return frozenset(
        row.endpoint.endpoint_id
        for row in rows.all(ENDPOINT)
        if resolve_endpoint_authority(row.endpoint.descriptor) is MessageAuthority.USER
    )


def receipt_cards(rows: RowReader) -> tuple[Card, ...]:
    """Every card the Agent posted, oldest first."""

    return tuple(
        Card(card, response_to(rows, card.message_id))
        for card in rows.where(MESSAGE, "request", "1")
    )


def opening_item(rows: ContextRows, ground: ReceiptGround) -> WorkItemId | None:
    """The one item that can carry the workspace's complete record.

    It is the only item, the Inference that opened the workspace created it,
    every later Inference served it, and no person has written since.
    """

    record = rows.context
    if (
        record.layer is not AgentRole.WORKSPACE
        or (ground.agent_opened and not ground.originating_requests)
        or ground.created_at is None
        or goal_revision(rows) > 0
    ):
        return None
    items = rows.page(WORK_ITEM, RowPage(limit=2))
    first = rows.readable(INFERENCE, RowPage(limit=1))
    if len(items) != 1 or not first:
        return None
    item, opener = items[0][1], first[0][1]
    if (
        isinstance(opener, StoredRowInvalid)
        or opener.communication_origin is not None
        or (
            opener.origin.input_message_id
            not in (None, record.opened_message_id, record.creation_message_id)
        )
    ):
        return None
    served = [
        code_run_public_execution_id(run)
        for run in code_run_figures(rows, item.work_item_id)
    ]
    opener_id = inference_public_id(opener.origin)
    created_by = (
        next(iter(served), None)
        if item.created_by_run_id is None
        else InferenceAddress(str(item.created_by_run_id))
    )
    if created_by != opener_id:
        return None
    serving = {
        opener_id,
        *(address for address in served if address is not None),
        *(
            inference_turn_public_id(turn)
            for turn in rows.figures(TURN, TurnFigures)
            if item.work_item_id in turn.work_item_ids
        ),
    }
    if len(serving) != sum(
        rows.count(INFERENCE, "phase", phase.value) for phase in InferencePhase
    ):
        return None
    return None if anyone_wrote(rows, person_endpoints(rows)) else item.work_item_id


def anyone_wrote(rows: RowReader, writers: Iterable[EndpointId]) -> bool:
    """Whether one of these Endpoints sent the Agent a text."""

    return any(
        rows.page(MESSAGE, RowPage(lookup=("writer", str(writer)), limit=1))
        for writer in writers
    )


def receipt_outcome(
    rows: ContextRows,
    item: WorkItemRecord,
    last: CodeRunFact | None,
    open_questions: int,
) -> DashboardReceiptOutcome:
    """How an item stands; `last` is the newest CodeRun that served it."""

    if item.phase is WorkPhase.COMPLETED:
        return DashboardReceiptOutcome.DELIVERED
    if item.phase is not WorkPhase.ACTIVE:
        return DashboardReceiptOutcome.NOT_FINISHED
    if open_questions:
        return DashboardReceiptOutcome.NEEDS_YOU
    if rows.context.paused or rows.context.lifecycle is not ContextLifecycle.OPEN:
        return DashboardReceiptOutcome.NOT_FINISHED
    if last is not None:
        # An Inference ends while its CodeRuns run, and each one's end wakes
        # the next: the item is at work while either is open.
        working = not last.settled or active_inference(rows) is not None
    else:
        creator = (
            None
            if item.created_by_run_id is None
            else shown_inference(rows, item.created_by_run_id)
        )
        working = (
            creator is not None
            and creator.lifecycle is not None
            and creator.lifecycle.phase is InferencePhase.QUEUED
        )
    if working:
        return DashboardReceiptOutcome.RUNNING
    if item.waiting_for is not None or rests_on_events(rows):
        return DashboardReceiptOutcome.WAITING
    return DashboardReceiptOutcome.NOT_FINISHED


def cards_by_item(
    rows: ContextRows, opening: WorkItemId | None, cards: Iterable[Card]
) -> defaultdict[WorkItemId | None, list[Card]]:
    """The cards of each WorkItem, and under None the ones nothing links to one.

    An item that declares it waits for a card owns it. Otherwise a card belongs
    to the one item the CodeRun that asked it serves.
    """

    declared = {
        item.waiting_for.target_id: item.work_item_id
        for item in rows.where(WORK_ITEM, *WORK_ITEM.unfinished)
        if item.waiting_for is not None
        and item.waiting_for.kind is WorkWaitKind.MESSAGE
    }
    asked: defaultdict[WorkItemId | None, list[Card]] = defaultdict(list)
    for card in cards:
        owner = declared.get(str(card.message.message_id), opening)
        if owner is None:
            served = _items_of_author(rows, card.message)
            owner = served[0] if len(served) == 1 else None
        asked[owner].append(card)
    return asked


def _items_of_author(
    rows: ContextRows, message: PostedCommunicationMessage
) -> tuple[WorkItemId, ...]:
    """What the CodeRun of this Context that posted a Message served."""

    author = message.code_run_id
    if author is None:
        origin = message.origin
        if origin is None or origin.context_id != rows.context.context_id:
            return ()
        author = str(origin.step_id)
    record = rows.get(CODE_RUN_RECORD, str(author))
    return () if record is None else record.work_item_ids


def _covered(spans: Iterable[tuple[float, float]]) -> float:
    """Total length covered by the spans, counting overlaps once."""

    total, covered_to = 0.0, -inf
    for start, end in sorted(spans):
        if end > covered_to:
            total += end - max(start, covered_to)
            covered_to = end
    return total


def _waited(
    cards: Iterable[Card], pending: frozenset[MessageId], start: float, end: float
) -> float:
    """How long the work waited for the person inside a range."""

    return _covered(
        (since, until)
        for card in cards
        if (until := card.waited(pending, end)) is not None
        and (since := max(start, card.message.occurred_at)) < until
    )


def context_summary(
    rows: ContextRows,
    ground: ReceiptGround,
    *,
    period: ReceiptPeriodFacts,
    cards: tuple[Card, ...],
) -> DashboardContextSummaryView:
    """What the whole Context took and asked."""

    pending = frozenset(card.message_id for card in ground.pending)
    last = rows.greatest(INFERENCE, "settled")
    settled_at = (
        None if last is None or last.lifecycle is None else last.lifecycle.settled_at
    )
    # The last Inference to end; the time runs on while one is open.
    ended_at = (
        ground.now
        if settled_at is None or active_inference(rows) is not None
        else min(ground.now, settled_at)
    )
    measures = period.measures
    return DashboardContextSummaryView(
        context_id=rows.context.context_id,
        cursor=encode_message_log_cursor(rows.position),
        observed_at=ground.now,
        created_at=ground.created_at,
        originating_requests=ground.originating_requests,
        outcome_at=None,
        elapsed_seconds=None
        if ground.created_at is None
        else max(0.0, ended_at - ground.created_at),
        waiting_on_person_seconds=_waited(cards, pending, 0.0, ended_at),
        active_seconds=measures.seconds(0.0, float(ground.now)),
        code_run_count=measures.code_run_count(0.0, inf),
        request_count=len(cards),
        open_request_count=len(pending),
        **spend_fields(measures.spend(ground.prices, 0.0, inf)),
    )


def summary(rows: ContextRows, ground: ReceiptGround) -> DashboardContextSummaryView:
    return context_summary(
        rows, ground, period=ReceiptPeriodFacts.of(rows), cards=receipt_cards(rows)
    )


@dataclass(frozen=True)
class _Receipts:
    """What the receipts of one Context share while they are put together."""

    rows: ContextRows
    ground: ReceiptGround
    # Every result as the results page lists it.
    listed: tuple[DashboardContextResultView, ...]

    @cached_property
    def period(self) -> ReceiptPeriodFacts:
        return ReceiptPeriodFacts.of(self.rows)

    @cached_property
    def opening(self) -> WorkItemId | None:
        return opening_item(self.rows, self.ground)

    @cached_property
    def cards(self) -> tuple[Card, ...]:
        return receipt_cards(self.rows)

    @cached_property
    def base(self) -> DashboardContextSummaryView:
        return context_summary(
            self.rows, self.ground, period=self.period, cards=self.cards
        )

    @cached_property
    def pending(self) -> frozenset[MessageId]:
        return frozenset(card.message_id for card in self.ground.pending)

    @cached_property
    def items(self) -> tuple[WorkItemRecord, ...]:
        return self.rows.all(WORK_ITEM)

    @cached_property
    def asked(self) -> defaultdict[WorkItemId | None, list[Card]]:
        return cards_by_item(self.rows, self.opening, self.cards)

    @cached_property
    def unread(self) -> defaultdict[WorkItemId, list[PostedCommunicationMessage]]:
        """What the Agent sent and the person has not read, by item.

        A Message no single item explains is shown where the work last moved.
        """

        moved = max(
            self.items, key=lambda item: item.clock.updated_at or 0.0, default=None
        )
        found: defaultdict[WorkItemId, list[PostedCommunicationMessage]] = defaultdict(
            list
        )
        for entry in delivered_messages(self.rows).unread:
            message = self.rows.get(MESSAGE, str(entry.message_id))
            if message is None or moved is None:
                continue
            served = _items_of_author(self.rows, message)
            owner = self.opening or (
                served[0] if len(served) == 1 else moved.work_item_id
            )
            found[owner].append(message)
        return found

    @cached_property
    def delivered(self) -> defaultdict[WorkItemId, list[DashboardContextResultView]]:
        """Each version an item delivered, under the title it gave it."""

        owners: defaultdict[MessageId, set[WorkItemId]] = defaultdict(set)
        titles: dict[tuple[WorkItemId, MessageId], str] = {}
        for stored in self.rows.all(RESULT_PUBLICATION):
            publication = stored.publication
            if publication.work_item_id is None:
                continue
            for ref in publication.refs:
                owners[ref.version_id].add(publication.work_item_id)
                if publication.title is not None:
                    titles[publication.work_item_id, ref.version_id] = publication.title
        found: defaultdict[WorkItemId, list[DashboardContextResultView]] = defaultdict(
            list
        )
        for stored in self.rows.all(RESULT_VERSION):
            version = stored.version
            identity = version.ref.version_id
            if version.work_item_id is not None:
                owners[identity].add(version.work_item_id)
            file = self.rows.get(RESOURCE, str(version.file.resource.resource_id))
            for owner in owners[identity]:
                found[owner].append(
                    published_result_view(
                        version,
                        None if file is None else str(file.media_type),
                        title=titles.get((owner, identity), version.title),
                        work_item_id=owner,
                    )
                )
        for result in self.listed:
            if result.work_item_id is not None and not owners.get(result.result_id):
                found[result.work_item_id].append(result)
        return found

    def runs_of(
        self, item: WorkItemRecord
    ) -> tuple[CodeRunFact | None, CodeRunFact | None]:
        """The first and last CodeRun that served an item, all for the opening one."""

        bounds = self.period.work_code_run_bounds.get(item.work_item_id)
        if item.work_item_id == self.opening:
            ends = (
                self.rows.page(CODE_RUN_RECORD, RowPage(limit=1)),
                self.rows.page(CODE_RUN_RECORD, RowPage(limit=1, newest_first=True)),
            )
            if ends[0]:
                bounds = str(ends[0][0][1].code_run_id), str(ends[1][0][1].code_run_id)
        if bounds is None:
            return None, None
        # One of several side by side may outlast the newest.
        running = next(
            (
                live.code_run_id
                for live in self.period.measures.live
                if live.code_run_id is not None and item.work_item_id in live.scope
            ),
            bounds[1],
        )
        return require_code_run(self.rows, bounds[0]), require_code_run(
            self.rows, running
        )


class _ItemReceipt(NamedTuple):
    row: DashboardReceiptRow
    evidence: tuple[MessageId, ...]
    versioned_by: tuple[MessageId, ...]
    events: frozenset[OccurredAt]


def _part(
    base: DashboardContextSummaryView,
    cards: list[Card],
    pending: frozenset[MessageId],
    *,
    elapsed: float | None = 0.0,
    active: float = 0.0,
    code_runs: int = 0,
    spend: JobSpend = NO_SPEND,
    created: OccurredAt | None = None,
    outcome_at: OccurredAt | None = None,
    waiting: float = 0.0,
) -> DashboardContextSummaryView:
    """The figures of some of a Context's work, beside those of the whole."""

    return DashboardContextSummaryView(
        context_id=base.context_id,
        cursor=base.cursor,
        observed_at=base.observed_at,
        created_at=created,
        originating_requests=(),
        outcome_at=outcome_at,
        elapsed_seconds=elapsed,
        waiting_on_person_seconds=waiting,
        active_seconds=active,
        code_run_count=code_runs,
        request_count=len(cards),
        open_request_count=sum(card.message.message_id in pending for card in cards),
        **spend_fields(spend),
    )


def _item_receipt(
    receipts: _Receipts, item: WorkItemRecord, start: OccurredAt, end: OccurredAt
) -> _ItemReceipt:
    rows, ground, base = receipts.rows, receipts.ground, receipts.base
    item_id, clock = item.work_item_id, item.clock
    is_opening = item_id == receipts.opening
    first, last = receipts.runs_of(item)
    started = clock.created_at
    if first is not None:
        started = first.submitted_at
        if first.inference_id is not None:
            opener = shown_inference(rows, first.inference_id)
            started = started if opener is None else opener.admitted_at
    settled = clock.terminal_at if item.phase.is_terminal else None
    cards = receipts.asked[item_id]
    open_cards = [
        card.message for card in cards if card.message.message_id in receipts.pending
    ]
    results = tuple(
        sorted(
            (result for result in receipts.listed if result.work_item_id == item_id)
            if is_opening
            else receipts.delivered[item_id],
            key=lambda result: result.committed_at,
            reverse=True,
        )
    )
    measures = receipts.period.work_measures.get(item_id)
    if is_opening:
        summary = base.model_copy(update={"outcome_at": settled})
    elif measures is None:
        # An item no CodeRun served has no measured time.
        summary = _part(
            base, cards, receipts.pending, created=started, outcome_at=settled
        )
        summary = summary.model_copy(update={"elapsed_seconds": None})
    else:
        summary = _part(
            base,
            cards,
            receipts.pending,
            elapsed=measures.elapsed(start, end),
            active=measures.seconds(0.0, float(ground.now)),
            code_runs=measures.code_run_count(0.0, inf),
            spend=measures.spend(ground.prices, 0.0, inf),
            created=started,
            outcome_at=settled,
        )
    if not is_opening:
        summary = summary.model_copy(
            update={
                "waiting_on_person_seconds": _waited(
                    cards, receipts.pending, started or start, settled or end
                )
            }
        )
    inference_id = item.created_by_run_id if last is None else last.inference_id
    inference = None if inference_id is None else shown_inference(rows, inference_id)
    lifecycle = None if inference is None else inference.lifecycle
    events = {*clock.events, *(result.committed_at for result in results)}
    if summary.created_at is not None and (first is not None or is_opening):
        events.add(summary.created_at)
    if settled is not None:
        events.add(settled)
    if (
        lifecycle is not None
        and lifecycle.phase in (InferencePhase.FAILED, InferencePhase.CANCELLED)
        and lifecycle.settled_at is not None
    ):
        events.add(lifecycle.settled_at)
    unread = receipts.unread[item_id]
    ended = current_end(rows, item)
    spoken = max((card.latest for card in cards), key=_at, default=None)
    named = (
        None if spoken is None else spoken.message_id,
        None if last is None else last.settled_message_id or last.submitted_message_id,
        None
        if inference is None or lifecycle is None
        else lifecycle.terminal_message_id or inference.admission_message_id,
        *(result.result_id for result in results),
    )
    return _ItemReceipt(
        row=DashboardReceiptRow(
            context_id=rows.context.context_id,
            work_item_id=item_id,
            version=int(clock.position),
            goal=item.goal,
            unread_message_count=len(unread),
            latest_unread_excerpt=message_start(unread[-1]) if unread else None,
            phase=DashboardContextWorkPhase(item.phase.value),
            updated_at=max(
                (
                    at
                    for at in (
                        clock.updated_at,
                        None if last is None else last.settled_at or last.submitted_at,
                        *(result.committed_at for result in results),
                    )
                    if at is not None
                ),
                default=None,
            ),
            latest_inference=None,
            cancellation_note=None if ended is None else ended.cancellation_note,
            pending_requests=request_views(rows.context.context_id, tuple(open_cards)),
            summary=summary,
            outcome=receipt_outcome(rows, item, last, len(open_cards)),
            results=results,
        ),
        evidence=(
            *(
                message.message_id
                for card in cards
                for message in card
                if message is not None
            ),
            *(result.result_id for result in receipts.delivered[item_id]),
            *(
                (rows.context.opened_message_id,)
                if is_opening and rows.context.opened_message_id is not None
                else ()
            ),
        ),
        versioned_by=tuple(identity for identity in named if identity is not None),
        events=frozenset(events),
    )


def range_summary(
    summary: DashboardContextSummaryView,
    measures: ReceiptMeasures | None,
    *,
    prices: ModelPrices,
    start: float,
    end: float,
    now: float,
) -> DashboardContextSummaryView:
    """A summary with only what was measured inside a range of time."""

    spend = NO_SPEND if measures is None else measures.spend(prices, start, end)
    return summary.model_copy(
        update={
            "active_seconds": 0.0
            if measures is None
            else measures.seconds(start, max(start, min(now, end))),
            "code_run_count": 0
            if measures is None
            else measures.code_run_count(start, end),
            **spend_fields(spend),
        }
    )


def newest_evidence(
    rows: ContextRows, *, ground: ReceiptGround, work_item_id: WorkItemId
) -> tuple[LogPosition, tuple[MessageId, ...]]:
    """The last question, answer and result of one item, and where that stands."""

    cards = cards_by_item(rows, opening_item(rows, ground), receipt_cards(rows))[
        work_item_id
    ]
    asked = max((card.message for card in cards), key=_at, default=None)
    answered = max(
        (card.response for card in cards if card.response is not None),
        key=_at,
        default=None,
    )
    result = max(
        (
            stored.version
            for stored in rows.where(RESULT_VERSION, "work_item", str(work_item_id))
        ),
        key=lambda version: version.occurred_at,
        default=None,
    )
    named = (
        None if asked is None else asked.message_id,
        None if answered is None else answered.message_id,
        None if result is None else result.ref.version_id,
    )
    return rows.position, tuple(identity for identity in named if identity is not None)


class ServedCodeRuns(NamedTuple):
    """The CodeRuns behind one receipt, and the Inference that stopped the work."""

    index: ReceiptCodeRunIndex | None
    stopped: DashboardInferenceSummaryView | None
    stopped_by: MessageId | None
    firing_ids: tuple[MessageId, ...] = ()
    event_fire_counts: tuple[tuple[MessageId, int], ...] = ()


def _item_subscription_runs(
    rows: ContextRows,
    served: tuple[CodeRunFigures, ...],
    *,
    work_item_id: WorkItemId,
    limit: int,
) -> tuple[tuple[CodeRunFigures, ...], dict[SubscriptionId, int]]:
    """CodeRuns of agent subscriptions registered for one item, bounded to endpoints when large."""

    subscriptions: list[SubscriptionId] = []
    seen_subscriptions: set[SubscriptionId] = set()
    for run in served:
        if run.work_item_ids != (work_item_id,) or run.claim_id is None:
            continue
        for operation in rows.where(OPERATION, "claim", str(run.claim_id)):
            if operation.request.name != EventOperation.REGISTER.value:
                continue
            result = operation.result
            if result is None or not isinstance(result.value, dict):
                continue
            identity = result.value.get("subscription_id")
            if not isinstance(identity, str):
                continue
            record = sound_subscription(rows, identity)
            if (
                record is not None
                and record.subscription.origin is EventSubscriptionOrigin.AGENT
                and record.fire_count > 0
                and record.subscription.subscription_id not in seen_subscriptions
            ):
                seen_subscriptions.add(record.subscription.subscription_id)
                subscriptions.append(record.subscription.subscription_id)
    if not subscriptions or limit < 1:
        return (), {}
    extra: list[CodeRunFigures] = []
    collapsed_totals: dict[SubscriptionId, int] = {}
    for subscription_id in subscriptions:
        lookup = ("source", str(subscription_id))
        total = rows.count(CODE_RUN_RECORD, "source", str(subscription_id))
        if total == 0:
            continue
        if total <= limit:
            page = rows.page(
                CODE_RUN_RECORD,
                RowPage(lookup=lookup, limit=limit),
            )
            for _, record in page:
                extra.append(CodeRunFigures.model_validate(record))
        else:
            # Read only oldest and newest endpoints; exact count comes from the lookup.
            oldest = rows.page(CODE_RUN_RECORD, RowPage(lookup=lookup, limit=1))
            newest = rows.page(
                CODE_RUN_RECORD,
                RowPage(lookup=lookup, limit=1, newest_first=True),
            )
            seen_ids: set[str] = set()
            for _, record in (*oldest, *newest):
                key = str(record.code_run_id)
                if key not in seen_ids:
                    seen_ids.add(key)
                    extra.append(CodeRunFigures.model_validate(record))
            collapsed_totals[subscription_id] = total
    return tuple(extra), collapsed_totals


def _firing_of_run(
    rows: ContextRows, run: CodeRunFigures
) -> tuple[SubscriptionId | None, MessageId] | None:
    """The agent subscription and EventFired message id that triggered one CodeRun."""

    if run.fired_message_id is not None:
        return run.subscription_id, run.fired_message_id
    address = code_run_public_execution_id(run)
    if address is None:
        return None
    woken = shown_inference(rows, address)
    waker = None if woken is None else woken.origin.input_message_id
    if waker is None:
        return None
    entry = sound_input(rows, waker)
    if entry is None or entry.name != EVENT_FIRED:
        return None
    fired = EventFired.model_validate(entry.body)
    record = sound_subscription(rows, fired.subscription_id)
    if (
        record is not None
        and record.subscription.origin is EventSubscriptionOrigin.AGENT
    ):
        return fired.subscription_id, waker
    return None


def _fold_firing_runs(
    rows: ContextRows,
    served: tuple[CodeRunFigures, ...],
    *,
    cut_times: tuple[OccurredAt, ...],
    collapsed_totals: dict[SubscriptionId, int],
    limit: int,
) -> tuple[
    tuple[CodeRunFigures, ...],
    tuple[MessageId, ...],
    tuple[tuple[MessageId, int], ...],
]:
    """Fold consecutive firings of one subscription to endpoint messages plus exact counts."""

    if limit < 1 or not served:
        return served, (), ()
    ordered = tuple(sorted(served, key=lambda run: (run.submitted_at, run.seq)))
    kept_runs: list[CodeRunFigures] = []
    # Each group is (subscription_id, runs, fire_ids, cut_bucket).
    groups: list[
        tuple[
            SubscriptionId | None,
            list[CodeRunFigures],
            list[MessageId],
            int,
        ]
    ] = []
    non_firing: list[CodeRunFigures] = []
    active_group: (
        tuple[SubscriptionId | None, list[CodeRunFigures], list[MessageId], int] | None
    ) = None
    for run in ordered:
        firing = _firing_of_run(rows, run)
        if firing is None:
            active_group = None
            non_firing.append(run)
            continue
        sub_id, fire_id = firing
        bucket = bisect_right(cut_times, run.submitted_at)
        if (
            active_group is not None
            and sub_id is not None
            and active_group[0] == sub_id
            and active_group[3] == bucket
        ):
            active_group[1].append(run)
            active_group[2].append(fire_id)
        else:
            active_group = (sub_id, [run], [fire_id], bucket)
            groups.append(active_group)

    # Distribute any lookup-collapsed subscription total across its endpoint group(s).
    sub_group_indices: defaultdict[SubscriptionId, list[int]] = defaultdict(list)
    for idx, (sub_id, _runs, _fires, _bucket) in enumerate(groups):
        if sub_id is not None and sub_id in collapsed_totals:
            sub_group_indices[sub_id].append(idx)

    selected_groups = groups[-limit:]
    selected_offset = len(groups) - len(selected_groups)
    kept_runs.extend(non_firing)
    firing_ids: list[MessageId] = []
    fire_counts: list[tuple[MessageId, int]] = []
    seen_fires: set[MessageId] = set()

    for rel_idx, (sub_id, runs, fires, _bucket) in enumerate(selected_groups):
        abs_idx = selected_offset + rel_idx
        unique_fires = list(dict.fromkeys(fires))
        total_fires = len(unique_fires)
        if sub_id is not None and sub_id in collapsed_totals:
            indices = sub_group_indices[sub_id]
            if len(indices) == 1:
                total_fires = collapsed_totals[sub_id]
            elif abs_idx == indices[0]:
                total_fires = max(1, collapsed_totals[sub_id] - (len(indices) - 1))
        first_fire, last_fire = unique_fires[0], unique_fires[-1]
        if total_fires > 1 and first_fire != last_fire:
            if first_fire not in seen_fires:
                seen_fires.add(first_fire)
                firing_ids.append(first_fire)
                if total_fires - 1 > 1:
                    fire_counts.append((first_fire, total_fires - 1))
            if last_fire not in seen_fires:
                seen_fires.add(last_fire)
                firing_ids.append(last_fire)
            kept_runs.append(runs[0])
            if runs[-1].code_run_id != runs[0].code_run_id:
                kept_runs.append(runs[-1])
        else:
            if first_fire not in seen_fires:
                seen_fires.add(first_fire)
                firing_ids.append(first_fire)
                if total_fires > 1:
                    fire_counts.append((first_fire, total_fires))
            kept_runs.extend(runs)

    kept_sorted = tuple(sorted(kept_runs, key=lambda run: (run.submitted_at, run.seq)))
    return kept_sorted, tuple(firing_ids), tuple(fire_counts)


def served_code_runs(
    rows: ContextRows,
    *,
    work_item_id: WorkItemId | None,
    stopped: bool,
    redact: Redact,
    firing_limit: int = 256,
    cut_times: tuple[OccurredAt, ...] = (),
) -> ServedCodeRuns:
    """The CodeRuns that served an item, or all of them for the opening one."""

    served = code_run_figures(rows, work_item_id)
    collapsed_totals: dict[SubscriptionId, int] = {}
    if work_item_id is not None:
        extra, collapsed_totals = _item_subscription_runs(
            rows, served, work_item_id=work_item_id, limit=firing_limit
        )
        if extra:
            by_id = {run.code_run_id: run for run in served}
            for run in extra:
                by_id.setdefault(run.code_run_id, run)
            served = tuple(sorted(by_id.values(), key=lambda run: run.seq))
    if not served:
        return ServedCodeRuns(None, None, None)
    last = served[-1]
    kept_runs, firing_ids, fire_counts = _fold_firing_runs(
        rows,
        served,
        cut_times=cut_times,
        collapsed_totals=collapsed_totals,
        limit=firing_limit,
    )
    index = ReceiptCodeRunIndex.of(rows, kept_runs)
    address = code_run_public_execution_id(last)
    inference = (
        None if not stopped or address is None else shown_inference(rows, address)
    )
    if (
        inference is None
        or inference.lifecycle is None
        or inference.lifecycle.phase
        not in (InferencePhase.FAILED, InferencePhase.CANCELLED)
    ):
        return ServedCodeRuns(index, None, None, firing_ids, fire_counts)
    return ServedCodeRuns(
        index,
        inference_summaries(rows, (inference,), redact=redact)[0],
        require_code_run(rows, str(last.code_run_id)).settled_message_id,
        firing_ids,
        fire_counts,
    )


def opening_words(
    rows: ContextRows, *, operation_id: OperationId, run_id: RunId | None
) -> tuple[DashboardOriginatingRequestView, ...]:
    """What the person had written to Personal when it opened a workspace."""

    operation = rows.get(OPERATION, str(operation_id))
    if (
        rows.context.layer is not AgentRole.PERSONAL
        or operation is None
        or operation.request.name != ContextHostOperation.OPEN.value
        or not isinstance(operation.origin, CodeRunOperationOrigin)
    ):
        return ()
    opened_by = rows.where(
        CODE_RUN_RECORD, "claim", str(operation.origin.claim_message_id)
    )
    address = code_run_public_execution_id(opened_by[0]) if opened_by else None
    inference = None if address is None else shown_inference(rows, address)
    if (
        inference is None
        or (origin := inference.communication_origin) is None
        or run_id not in (None, inference.origin.run_id)
    ):
        return ()
    # An input keeps the Message it carries after it settles.
    inputs = (
        sound_input(rows, identity)
        for identity in (
            inference.origin.input_message_id,
            *inference.additional_input_ids,
        )
        if identity is not None
    )
    sent = dict.fromkeys(
        (
            origin.message_id,
            *(
                entry.source_message_id
                for entry in inputs
                if entry is not None and entry.source_message_id is not None
            ),
        )
    )
    people = person_endpoints(rows)
    return tuple(
        sorted(
            (
                DashboardOriginatingRequestView(
                    text=message.content.text, sent_at=message.occurred_at
                )
                for identity in sent
                if (message := rows.get(MESSAGE, str(identity))) is not None
                and message.sender_endpoint_id in people
                and message.addressing is MessageAddressing.DIRECTED
                and message.occurred_at <= inference.admitted_at
                and isinstance(message.content, TextMessageContent)
            ),
            key=lambda request: request.sent_at,
        )
    )


def _at(message: PostedCommunicationMessage) -> float:
    return message.occurred_at


def message_start(message: PostedCommunicationMessage) -> str:
    return " ".join(message_preview_text(message).split())[:120]


def receipt_directory(
    rows: ContextRows,
    ground: ReceiptGround,
    listed: tuple[DashboardContextResultView, ...],
) -> ReceiptDirectory:
    """The receipt of every WorkItem, and of the work no item owns."""

    receipts = _Receipts(rows, ground, listed)
    base, opening, period = receipts.base, receipts.opening, receipts.period
    end = ground.now
    start = min(end, ground.created_at or end)
    made = {
        item.work_item_id: _item_receipt(receipts, item, start, end)
        for item in receipts.items
    }
    remainder = receipts.asked[None]
    waiting = _waited(remainder, receipts.pending, start, end)
    # A CodeRun shared by several items counts in each item's row, so the
    # workspace figures come from the Context, never from summed rows.
    unattributed = (
        _part(base, remainder, receipts.pending, waiting=waiting)
        if opening is not None
        else _part(
            base,
            remainder,
            receipts.pending,
            elapsed=max(0.0, end - start - period.measures.elapsed(start, end)),
            active=period.unowned.seconds(start, end),
            code_runs=period.unowned.code_run_count(0.0, inf),
            spend=period.unowned.spend(ground.prices, 0.0, inf),
            waiting=waiting,
        )
    )
    by_item = {item_id: receipt.row for item_id, receipt in made.items()}
    return ReceiptDirectory(
        prices=ground.prices,
        period=period,
        opening_item=opening,
        by_item=by_item,
        evidence={item_id: receipt.evidence for item_id, receipt in made.items()},
        versioned_by={
            item_id: receipt.versioned_by for item_id, receipt in made.items()
        },
        event_times=tuple(
            sorted(
                (at, item_id)
                for item_id, receipt in made.items()
                for at in receipt.events
            )
        ),
        open_items=tuple(
            item.work_item_id for item in receipts.items if not item.phase.is_terminal
        ),
        view=DashboardWorkspaceReceipts(
            context_id=rows.context.context_id,
            title=context_display_title(rows.context),
            totals=base
            if opening is not None
            else base.model_copy(update={"elapsed_seconds": end - start}),
            items=tuple(
                sorted(
                    by_item.values(),
                    key=lambda row: (row.summary.created_at or 0, row.work_item_id),
                )
            ),
            unattributed=unattributed,
            unassigned_results=tuple(
                result for result in listed if result.work_item_id is None
            ),
            pending_requests=request_views(rows.context.context_id, ground.pending),
            continuation_conditions=triggers(rows),
        ),
    )


__all__ = [
    "Card",
    "ReceiptDirectory",
    "ReceiptGround",
    "anyone_wrote",
    "cards_by_item",
    "context_summary",
    "message_start",
    "newest_evidence",
    "opening_item",
    "opening_words",
    "person_endpoints",
    "range_summary",
    "receipt_cards",
    "receipt_directory",
    "receipt_outcome",
    "served_code_runs",
    "summary",
]
