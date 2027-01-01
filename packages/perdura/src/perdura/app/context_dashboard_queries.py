"""The Dashboard's pages of Contexts, each asked of the rows it shows.

A page asks one question of each Context it covers. What the rows do not hold,
such as who opened a Context or where a fact stands in its log, is read beside it.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from functools import partial, wraps
from itertools import pairwise
from math import inf
from typing import Concatenate, Protocol

from anyio import to_thread
from anyio.lowlevel import checkpoint
from perdura.abi.context import ContextLifecycle
from perdura.abi.observability import (
    ContextUnavailableCause,
)
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticRecord,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.closed_child_figures import (
    ClosedChildFigures,
    ClosedChildFiguresCache,
)
from perdura.app.code_run_facts import require_code_run
from perdura.app.context_activity_queries import ContextActivityQueries
from perdura.app.context_actor_access import (
    ContextRuntimeUnavailableError,
)
from perdura.app.context_conversation_dispatch import PersonalRequestDelegation
from perdura.app.context_delivery_page import (
    DeliverySource,
    delivery_excerpts,
    delivery_page,
)
from perdura.app.context_receipt_period import (
    ClosedReceiptTotals,
    ReceiptPeriodFacts,
    receipt_period,
)
from perdura.app.context_receipt_projection import receipt_code_run_groups
from perdura.app.context_result_page import ResultSource, read_result_page
from perdura.app.context_result_queries import (
    ContextResultQueries,
)
from perdura.app.context_work_now import LiveInference, WorkNow, request_views
from perdura.app.directory_rows import (
    DirectoryFacts,
    HomeChildFacts,
    HomeFacts,
    context_face,
    directory_row,
    home_child_facts,
    home_facts,
    progress,
)
from perdura.app.inference_views import (
    Redact,
    inference_detail,
    inference_list,
)
from perdura.app.receipt_rows import (
    ReceiptDirectory,
    ReceiptGround,
    newest_evidence,
    opening_words,
    range_summary,
    receipt_directory,
    served_code_runs,
    summary,
)
from perdura.app.reclaimed_workspace_reopening import was_reclaimed
from perdura.app.unavailable_contexts import (
    context_being_created,
    unavailable_context,
)
from perdura.app.work_item_views import work_item_detail
from perdura.contracts.dashboard.activity import (
    validate_activity_time_bounds,
)
from perdura.contracts.dashboard.contexts import (
    DashboardApplicationListView,
    DashboardAttentionView,
    DashboardContextAlertView,
    DashboardContextApplicationListView,
    DashboardContextApplicationView,
    DashboardContextAvailability,
    DashboardContextContinuationView,
    DashboardContextDetailView,
    DashboardContextDirectoryItemView,
    DashboardContextDirectoryView,
    DashboardContextProgressView,
    DashboardContextRequestView,
    DashboardContextResultDetailView,
    DashboardContextResultListView,
    DashboardContextResultView,
    DashboardContextSummaryView,
    DashboardContextWorkPhase,
    DashboardOriginatingRequestView,
    DashboardPersonalContextView,
    DashboardProviderRetryView,
    DashboardWorkspaceFolderView,
    DashboardWorkspaceResultListView,
    DashboardWorkspaceResultSourceView,
)
from perdura.contracts.dashboard.deliveries import DashboardDeliveryPage
from perdura.contracts.dashboard.inferences import (
    DashboardInferenceDetailView,
    DashboardInferenceListView,
)
from perdura.contracts.dashboard.receipts import (
    DashboardHomeWork,
    DashboardHomeWorkspace,
    DashboardItemReceipt,
    DashboardReceiptOutcome,
    DashboardReceiptPeriod,
    DashboardReceiptRow,
    DashboardWorkspaceDirectoryView,
    DashboardWorkspaceReceipts,
)
from perdura.contracts.dashboard.result_page import DashboardResultPage
from perdura.contracts.dashboard.work_items import (
    DashboardContextWorkItemDetailView,
    DashboardDelegationUnavailable,
    DashboardPersonalDelegationView,
)
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.contracts.public.context_list import PublicUnavailableContext
from perdura.kernel.communication.deliveries import delivered_messages
from perdura.kernel.communication.models import (
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_run_state import (
    inference_public_id,
)
from perdura.kernel.context.display_title import context_display_title
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import addressed_inference
from perdura.kernel.context.work.end_rows import ends_of
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkPhase,
)
from perdura.kernel.context.workspace import workspace_of
from perdura.kernel.execution.usage import (
    ModelPrices,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.dashboard_seen import InstanceDashboardSeenState
from perdura.kernel.messaging.message_log import CommandCommitReceipt
from perdura.primitive.dashboard_seen import DashboardSeenKind
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    WorkItemId,
)


class ContextDashboardReadPort(Protocol):
    def reading(self, context_id: ContextId) -> AbstractAsyncContextManager[None]:
        """Held by a request for as long as it asks one Context."""
        ...

    async def directory(self, call: BoundaryCallContext) -> ContextDirectory: ...
    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT: ...
    async def applications(
        self,
        call: BoundaryCallContext,
        state: ContextNow,
        inference_id: InferenceAddress | None = None,
    ) -> tuple[DashboardContextApplicationView, ...]: ...
    async def own_applications(
        self, call: BoundaryCallContext, lineage: tuple[ContextRecord, ...]
    ) -> tuple[DashboardContextApplicationView, ...]:
        """The apps that belong to the last of these Contexts, its ancestors first."""
        ...

    async def pending_requests(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> tuple[PostedCommunicationMessage, ...]: ...
    async def workspace_folder(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> DashboardWorkspaceFolderView | None: ...
    async def command_receipt(
        self, call: BoundaryCallContext, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...
    async def stored_alerts(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> tuple[DashboardContextAlertView, ...]: ...

    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None:
        """The current title its store records, read without its owner.

        None when the store cannot be read either.
        """
        ...

    async def receipt_positions(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        through: LogPosition,
        identities: tuple[MessageId, ...],
    ) -> tuple[int, dict[MessageId, int]]:
        """Where the Context last changed what it declares, and each fact named."""
        ...


@dataclass(frozen=True)
class _Read[AnswerT]:
    """What one Context of the directory answered, or why it cannot be read."""

    entry: ContextDirectoryEntry
    answer: AnswerT | None
    error: ContextRuntimeUnavailableError | None = None


@dataclass(frozen=True)
class _Row:
    """One Context as the directory lists it."""

    item: DashboardContextDirectoryItemView
    # None for a Context that cannot be read.
    facts: DirectoryFacts | None = None
    failed_owner_alerts: tuple[DashboardContextAlertView, ...] = ()
    results: tuple[DashboardContextResultView, ...] = ()
    pending_requests: tuple[DashboardContextRequestView, ...] = ()
    # None unless its page is Home and the Context is open.
    home: HomeFacts | None = None


@dataclass(frozen=True, slots=True)
class _OpenHomeSource:
    """One open Context contributing live work and totals to a Home row."""

    context_id: ContextId
    created_at: OccurredAt | None
    latest_activity_at: OccurredAt | None
    paused: bool
    work: WorkNow
    home: HomeFacts
    pending_requests: tuple[DashboardContextRequestView, ...]


@dataclass(frozen=True)
class _ReceiptPage:
    directory: ReceiptDirectory
    position: LogPosition
    # Where the facts that move a receipt stand in the log.
    positions: Mapping[MessageId, int]


def _period_child_read(
    rows: ContextRows,
) -> tuple[ReceiptPeriodFacts, HomeChildFacts | None]:
    if rows.context.lifecycle is ContextLifecycle.CLOSED:
        child = home_child_facts(rows)
        return child.home.period, child
    return ReceiptPeriodFacts.of(rows), None


def _personal_delegation_row(
    workspace_id: ContextId, sent: PersonalRequestDelegation
) -> DashboardPersonalDelegationView:
    """One delegation row; a Workspace that cannot be read states why."""

    if sent.item is not None:
        return DashboardPersonalDelegationView(
            request_message_id=sent.request_id,
            workspace_id=workspace_id,
            work_item_id=sent.item.work_item_id,
            goal=sent.item.goal,
            phase=DashboardContextWorkPhase(sent.item.phase.value),
        )
    unavailable = sent.unavailable
    if unavailable is None:
        raise ValueError("A delegation without its WorkItem must say why")
    cause, failure, plugins = unavailable.seen_from(workspace_id)
    outcome = sent.record.outcome
    return DashboardPersonalDelegationView(
        request_message_id=sent.request_id,
        workspace_id=workspace_id,
        work_item_id=sent.record.work_item_id,
        goal=sent.record.task,
        phase=None
        if outcome is None
        else DashboardContextWorkPhase(outcome.phase.value),
        unavailable=DashboardDelegationUnavailable(
            context_id=unavailable.context_id,
            cause=cause,
            failure=failure,
            plugins=plugins,
        ),
    )


def _shown_inference(
    rows: ContextRows, *, address: InferenceAddress | None
) -> tuple[ContextNow, InferenceAddress | None]:
    """A Context and the address its pages show for the Inference asked for."""

    now = context_now(rows)
    if address is None:
        return now, None
    found = addressed_inference(rows, address)
    if found is None:
        raise LookupError(
            f"Inference does not exist in Context {now.record.context_id}: {address}"
        )
    return now, inference_public_id(found.origin)


def _of_one_context[**P, AnswerT](
    page: Callable[
        Concatenate[ContextDashboardQueries, BoundaryCallContext, ContextId, P],
        Awaitable[AnswerT],
    ],
) -> Callable[
    Concatenate[ContextDashboardQueries, BoundaryCallContext, ContextId, P],
    Coroutine[None, None, AnswerT],
]:
    """A page that asks one Context several questions opens its store once."""

    @wraps(page)
    async def read(
        self: ContextDashboardQueries,
        call: BoundaryCallContext,
        context_id: ContextId,
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> AnswerT:
        async with self._port.reading(context_id):
            return await page(self, call, context_id, *args, **kwargs)

    return read


async def _no_mask() -> Redact:
    return lambda text: text


class ContextDashboardQueries:
    def __init__(
        self,
        port: ContextDashboardReadPort,
        *,
        clock: Callable[[], OccurredAt],
        result_queries: ContextResultQueries,
        activity_queries: ContextActivityQueries,
        closed_children: ClosedChildFiguresCache,
        work_handoffs: Callable[
            [ContextId, ContextId, frozenset[MessageId]],
            Awaitable[tuple[PersonalRequestDelegation, ...]],
        ]
        | None = None,
        observers_stopped: Callable[[ContextId], str | None] = lambda _context: None,
        dashboard_seen: Callable[
            [], InstanceDashboardSeenState
        ] = InstanceDashboardSeenState,
        read_model_prices: Callable[[], ModelPrices] = ModelPrices,
        failure_mask: Callable[[], Awaitable[Redact]] = _no_mask,
        inference_diagnostic: Callable[
            [ContextId, OperationId], RuntimeDiagnosticRecord | None
        ] = lambda _context, _inference: None,
    ) -> None:
        self._port = port
        self._clock = clock
        self._results = result_queries
        self._work_handoffs = work_handoffs
        self._receipt_activity = activity_queries
        self._observers_stopped = observers_stopped
        self._dashboard_seen = dashboard_seen
        self._read_model_prices = read_model_prices
        self._failure_mask = failure_mask
        self._inference_diagnostic = inference_diagnostic
        self._closed_children = closed_children

    async def _closed_child_figures(
        self, call: BoundaryCallContext, child: HomeChildFacts
    ) -> ClosedChildFigures:
        updated_at = max(
            (
                at
                for at in (child.latest_activity_at, child.home.updated_at)
                if at is not None
            ),
            default=None,
        )
        return ClosedChildFigures(
            updated_at=child.opened_at if updated_at is None else updated_at,
            totals=ClosedReceiptTotals.of(child.home.period),
        )

    @_of_one_context
    async def _read_home_child(
        self, call: BoundaryCallContext, child_id: ContextId, now: OccurredAt
    ) -> tuple[
        ClosedChildFigures
        | _OpenHomeSource
        | tuple[OccurredAt | None, ReceiptPeriodFacts]
        | None,
        ClosedChildFigures | None,
    ]:
        child = await self._port.read(call, child_id, home_child_facts)
        if child.record.lifecycle is ContextLifecycle.CLOSED:
            figures = await self._closed_child_figures(call, child)
            answer: (
                ClosedChildFigures | tuple[OccurredAt | None, ReceiptPeriodFacts]
            ) = (
                figures
                if figures.totals.lies_within(0.0, float(now))
                else (figures.updated_at, child.home.period)
            )
            return answer, figures
        if child.work is None:
            return None, None
        cards = await self._port.pending_requests(call, child_id)
        return (
            _OpenHomeSource(
                context_id=child_id,
                created_at=child.opened_at,
                latest_activity_at=child.latest_activity_at,
                paused=child.record.paused,
                work=child.work,
                home=child.home,
                pending_requests=request_views(child_id, cards),
            ),
            None,
        )

    @_of_one_context
    async def _read_period_child(
        self, call: BoundaryCallContext, child_id: ContextId
    ) -> tuple[ReceiptPeriodFacts, ClosedChildFigures | None]:
        period, closed_child = await self._ask(call, child_id, _period_child_read)
        figures = (
            None
            if closed_child is None
            else await self._closed_child_figures(call, closed_child)
        )
        return period, figures

    async def _read_row(
        self,
        call: BoundaryCallContext,
        entry: ContextDirectoryEntry,
        *,
        include_home: bool = False,
        include_alerts: bool = False,
    ) -> Callable[[Redact], _Row]:
        """Read one Context; its row is shown once a page can mask all of them."""

        owner = entry.intent.context_id
        try:
            async with self._port.reading(owner):
                cards = await self._port.pending_requests(call, owner)
                read = await self._port.read(call, owner, directory_row)
                is_open = read.facts.now.record.lifecycle is ContextLifecycle.OPEN
                home = (
                    await self._port.read(call, owner, home_facts)
                    if include_home and is_open
                    else None
                )
            return partial(self._row, read.facts, read.opened_at, cards, home)
        except ContextRuntimeUnavailableError as error:
            alerts = (
                await self._port.stored_alerts(call, owner) if include_alerts else ()
            )
            unavailable = _Row(
                await self._unavailable(call, entry, error), failed_owner_alerts=alerts
            )
            return lambda _redact: unavailable

    async def _each[AnswerT](
        self,
        call: BoundaryCallContext,
        read: Callable[[ContextId], Awaitable[AnswerT]],
    ) -> tuple[_Read[AnswerT], ...]:
        """Ask every Context of the directory; one that cannot answer says so."""

        answers: list[_Read[AnswerT]] = []
        for entry in (await self._port.directory(call)).entries:
            await checkpoint()
            if entry.phase is ContextProvisioningPhase.DELETING:
                continue
            try:
                answers.append(_Read(entry, await read(entry.intent.context_id)))
            except ContextRuntimeUnavailableError as error:
                answers.append(_Read(entry, None, error))
        return tuple(answers)

    async def _rows(
        self, call: BoundaryCallContext, *, include_alerts: bool = False
    ) -> tuple[_Row, ...]:
        rows: list[Callable[[Redact], _Row]] = []
        for entry in (await self._port.directory(call)).entries:
            await checkpoint()
            if entry.phase is ContextProvisioningPhase.DELETING:
                continue
            rows.append(
                await self._read_row(call, entry, include_alerts=include_alerts)
            )
        return await self._shown(rows)

    async def _shown(
        self, rows: Sequence[Callable[[Redact], _Row]]
    ) -> tuple[_Row, ...]:
        return await self._masked(lambda redact: tuple(row(redact) for row in rows))

    def _row(
        self,
        facts: DirectoryFacts,
        opened_at: OccurredAt | None,
        cards: tuple[PostedCommunicationMessage, ...],
        home: HomeFacts | None,
        redact: Redact,
    ) -> _Row:
        record = facts.now.record
        owner = record.context_id
        results = facts.delivered.items
        pending = request_views(owner, cards)
        # What it asks is shown before what it delivered.
        preview = (
            min(pending, key=lambda request: str(request.message_id))
            if pending
            else max(
                results,
                key=lambda result: (result.committed_at, str(result.result_id)),
                default=None,
            )
        )
        stopped = self._observers_stopped(owner)
        return _Row(
            item=DashboardContextDirectoryItemView(
                context_id=owner,
                parent_context_id=record.parent_context_id,
                layer=record.layer,
                title=context_display_title(record),
                title_is_fallback=record.title is None,
                instructions=record.instructions,
                lifecycle=record.lifecycle,
                revision=record.revision,
                availability=DashboardContextAvailability.AVAILABLE
                if stopped is None
                else DashboardContextAvailability.UNAVAILABLE,
                unavailable_reason=stopped,
                created_at=opened_at,
                latest_activity_at=facts.latest_activity_at,
                cursor=encode_message_log_cursor(facts.now.position),
                responsible=facts.responsible,
                latest_inference=None
                if facts.latest_inference is None
                else facts.latest_inference.summary(redact),
                pending_request_count=len(pending),
                unread_count=facts.unread.count,
                first_unread=facts.unread.first,
                latest_unread_excerpt=facts.unread.latest_excerpt,
                failed_inference_count=int(facts.needs_attention),
                active_work_item_count=facts.open_items,
                result_head_count=len(results),
                contextual_preview=preview,
                next_timer_fire_at=facts.next_timer_fire_at,
                waits_only_for_reply=facts.work.waits_only_for_reply,
                code_execution=facts.work.code,
                paused=record.paused,
                provider_retry=self._provider_retry(owner, facts.work.live),
            ),
            facts=facts,
            results=results,
            pending_requests=pending,
            home=home,
        )

    async def _unavailable(
        self,
        call: BoundaryCallContext,
        entry: ContextDirectoryEntry,
        error: ContextRuntimeUnavailableError | None,
    ) -> DashboardContextDirectoryItemView:
        if error is None:
            raise ValueError("A Context that did not answer states why")
        owner = entry.intent.context_id
        inherited = error.context_id != owner
        return DashboardContextDirectoryItemView(
            context_id=owner,
            parent_context_id=entry.intent.parent_context_id,
            layer=entry.intent.layer,
            # Its owner cannot serve; its stored current record may still name it.
            title=await self._port.stored_title(call, owner),
            instructions=None,
            lifecycle=None,
            revision=None,
            availability=DashboardContextAvailability.UNAVAILABLE,
            unavailable_reason="Context current state is unavailable",
            unavailable_context_id=error.context_id,
            unavailable_cause=ContextUnavailableCause.PARENT_UNAVAILABLE
            if inherited
            else error.cause,
            unavailable_failure=None if inherited else error.failure,
            unavailable_plugins=() if inherited else error.plugins,
        )

    def _provider_retry(
        self, context_id: ContextId, live: LiveInference | None
    ) -> DashboardProviderRetryView | None:
        """The model request the live Inference waits to send again, if one does.

        The retry loop records each failed attempt with the wait before the
        next; it is current until that request settles. An Inference that runs
        its code as CodeRuns stays queued until it ends.
        """

        if live is None:
            return None
        record = self._inference_diagnostic(context_id, live.inference_id)
        if (
            record is None
            or record.code is not RuntimeDiagnosticCode.INFERENCE_RETRY
            or record.attempt is None
            or record.delay_ms is None
            or (live.answered_at is not None and live.answered_at >= record.occurred_at)
        ):
            return None
        return DashboardProviderRetryView(
            attempts=record.attempt,
            next_attempt_at=OccurredAt(record.occurred_at + record.delay_ms / 1000),
        )

    async def directory(
        self, call: BoundaryCallContext
    ) -> DashboardContextDirectoryView:
        rows = await self._rows(call)
        return DashboardContextDirectoryView(
            observed_at=self._clock(), items=tuple(row.item for row in rows)
        )

    async def workspaces(
        self, call: BoundaryCallContext, *, include_home: bool = False
    ) -> DashboardWorkspaceDirectoryView:
        directory = await self._port.directory(call)
        live = tuple(
            entry
            for entry in directory.entries
            if entry.phase is not ContextProvisioningPhase.DELETING
        )
        self._closed_children.prune(
            frozenset(entry.intent.context_id for entry in live)
        )
        children: dict[ContextId, list[ContextId]] = {}
        workspace_entries: list[ContextDirectoryEntry] = []
        for entry in live:
            if entry.intent.layer is AgentRole.WORKSPACE:
                workspace_entries.append(entry)
            elif (
                entry.intent.layer is AgentRole.CHILD
                and entry.intent.parent_context_id is not None
            ):
                children.setdefault(entry.intent.parent_context_id, []).append(
                    entry.intent.context_id
                )
        read_rows: list[Callable[[Redact], _Row]] = []
        for entry in workspace_entries:
            await checkpoint()
            read_rows.append(
                await self._read_row(call, entry, include_home=include_home)
            )
        workspace_rows = await self._shown(read_rows)
        workspaces: list[DashboardContextDirectoryItemView] = []
        descendants_by_workspace: dict[ContextId, tuple[ContextId, ...]] = {}
        for row in workspace_rows:
            descendants = list(children.get(row.item.context_id, ()))
            for descendant in descendants:
                descendants.extend(children.get(descendant, ()))
            lineage = tuple(descendants)
            descendants_by_workspace[row.item.context_id] = lineage
            workspaces.append(
                row.item.model_copy(update={"descendant_context_ids": lineage})
            )
        home: list[DashboardHomeWorkspace] = []
        if include_home:
            prices = await to_thread.run_sync(self._read_model_prices)
            for row in workspace_rows:
                if (
                    row.item.availability is not DashboardContextAvailability.AVAILABLE
                    or row.facts is None
                    or row.home is None
                ):
                    continue
                home.append(
                    await self._home_workspace(
                        call,
                        row,
                        row.facts,
                        row.home,
                        descendants_by_workspace[row.item.context_id],
                        prices,
                    )
                )
        return DashboardWorkspaceDirectoryView(
            observed_at=self._clock(), items=tuple(workspaces), home=tuple(home)
        )

    async def _home_workspace(
        self,
        call: BoundaryCallContext,
        workspace: _Row,
        facts: DirectoryFacts,
        home: HomeFacts,
        descendants: tuple[ContextId, ...],
        prices: ModelPrices,
    ) -> DashboardHomeWorkspace:
        now = self._clock()
        open_sources: list[_OpenHomeSource] = [
            _OpenHomeSource(
                context_id=workspace.item.context_id,
                created_at=workspace.item.created_at,
                latest_activity_at=workspace.item.latest_activity_at,
                paused=facts.now.record.paused,
                work=facts.work,
                home=home,
                pending_requests=workspace.pending_requests,
            )
        ]
        closed_totals: list[ClosedReceiptTotals] = []
        periods: list[ReceiptPeriodFacts] = [home.period]
        updated: list[OccurredAt | None] = [
            workspace.item.created_at,
            workspace.item.latest_activity_at,
            home.updated_at,
        ]
        incomplete = False
        for child_id in descendants:
            if self._observers_stopped(child_id) is not None:
                incomplete = True
                continue
            try:
                outcome = await self._closed_children.get_or_read(
                    child_id,
                    accept=lambda cached: cached.totals.lies_within(0.0, float(now)),
                    read=partial(self._read_home_child, call, child_id, now),
                )
            except ContextRuntimeUnavailableError:
                incomplete = True
                continue
            if isinstance(outcome, ClosedChildFigures):
                updated.append(outcome.updated_at)
                closed_totals.append(outcome.totals)
            elif isinstance(outcome, _OpenHomeSource):
                open_sources.append(outcome)
                updated.extend(
                    (
                        outcome.created_at,
                        outcome.latest_activity_at,
                        outcome.home.updated_at,
                    )
                )
                periods.append(outcome.home.period)
            elif outcome is not None:
                updated.append(outcome[0])
                periods.append(outcome[1])
        active = False
        selected: tuple[ContextId, WorkItemRecord] | None = None
        triggers: list[DashboardContextContinuationView] = []
        for source in open_sources:
            triggers.extend(
                rule for rule in source.work.triggers if rule.next_fire_at is not None
            )
            running = source.work.live is not None and not source.paused
            active |= running
            if selected is None and source.home.under_way is not None:
                if running or not source.work.waits_only_for_reply:
                    selected = source.context_id, source.home.under_way
        return DashboardHomeWorkspace(
            context_id=workspace.item.context_id,
            updated_at=max((at for at in updated if at is not None), default=None),
            totals=await to_thread.run_sync(
                partial(
                    receipt_period,
                    tuple(periods),
                    prices,
                    now,
                    since=0,
                    until=float(now),
                    day_starts=(),
                    incomplete=incomplete,
                    closed=tuple(closed_totals),
                )
            ),
            working=active or selected is not None,
            work=None
            if selected is None
            or any(source.pending_requests for source in open_sources)
            else await self._home_work(call, *selected),
            triggers=tuple(triggers),
        )

    @_of_one_context
    async def _home_work(
        self, call: BoundaryCallContext, owner: ContextId, item: WorkItemRecord
    ) -> DashboardHomeWork:
        ground = await self._ground(call, owner)
        position, evidence = await self._ask(
            call,
            owner,
            partial(newest_evidence, ground=ground, work_item_id=item.work_item_id),
        )
        ended: tuple[MessageId, ...] = ()
        if item.clock.terminal_at is not None:
            ends = await self._ask(
                call, owner, partial(ends_of, work_item_id=item.work_item_id)
            )
            newest = {
                end.phase: end.terminal_message_id
                for end in ends
                if end.position <= position
                and (
                    end.phase is WorkPhase.CANCELLED
                    or end.publication is not None
                    or end.legacy_result is not None
                )
            }
            ended = tuple(newest.values())
        return DashboardHomeWork(
            context_id=owner,
            work_item_id=item.work_item_id,
            goal=item.goal,
            activity=await self._receipt_activity.receipt_facts(
                call, owner, (*ended, *evidence), high_water=position
            ),
            code_run_counts={},
        )

    async def personal_delegations(
        self, call: BoundaryCallContext, request_ids: frozenset[MessageId]
    ) -> tuple[DashboardPersonalDelegationView, ...]:
        if self._work_handoffs is None:
            return ()
        directory = await self._port.directory(call)
        personal_id = directory.personal_context_id
        if personal_id is None:
            return ()
        rows = []
        for entry in directory.entries:
            if (
                entry.phase is not ContextProvisioningPhase.READY
                or entry.intent.layer is not AgentRole.WORKSPACE
                or entry.intent.parent_context_id != personal_id
            ):
                continue
            try:
                work = await self._work_handoffs(
                    entry.intent.context_id, personal_id, request_ids
                )
            except ContextRuntimeUnavailableError:
                # Personal itself cannot be read; its conversation says why.
                continue
            rows.extend(
                _personal_delegation_row(entry.intent.context_id, sent) for sent in work
            )
        return tuple(rows)

    async def attention(self, call: BoundaryCallContext) -> DashboardAttentionView:
        rows = await self._rows(call, include_alerts=True)
        known = tuple((row, row.facts) for row in rows if row.facts is not None)
        return DashboardAttentionView(
            observed_at=self._clock(),
            # Oldest first across workspaces; the stable sort keeps one
            # workspace's requests in their recorded order.
            pending_requests=tuple(
                sorted(
                    (request for row in rows for request in row.pending_requests),
                    key=lambda request: request.asked_at,
                )
            ),
            alerts=tuple(
                alert
                for row in rows
                for alert in (
                    row.facts.alerts
                    if row.facts is not None
                    else row.failed_owner_alerts
                )
            ),
            failed_inferences=tuple(
                row.item.latest_inference
                for row, facts in known
                if facts.needs_attention and row.item.latest_inference is not None
            ),
            submissions=self._with_result_seen(
                result for row in rows for result in row.results
            ),
            sources=tuple(row.item for row in rows),
        )

    async def deliveries(
        self,
        call: BoundaryCallContext,
        *,
        since: float | None,
        until: float | None,
        limit: int,
        cursor: str | None,
    ) -> DashboardDeliveryPage:
        """The messages Agents sent the person, across every readable Context."""

        validate_activity_time_bounds(since, until)
        reads = await self._each(
            call, lambda owner: self._ask(call, owner, delivered_messages)
        )
        page = delivery_page(
            tuple(
                DeliverySource(read.entry.intent.context_id, read.answer)
                for read in reads
                if read.answer is not None
            ),
            since=since,
            until=until,
            limit=limit,
            cursor=cursor,
        )
        shown: defaultdict[ContextId, list[MessageId]] = defaultdict(list)
        for _, owner, entry in page.entries:
            shown[owner].append(entry.message_id)
        excerpts: dict[tuple[ContextId, MessageId], str] = {}
        for owner, identities in shown.items():
            texts = await self._ask(
                call, owner, partial(delivery_excerpts, identities=tuple(identities))
            )
            excerpts.update(
                ((owner, identity), text) for identity, text in texts.items()
            )
        return page.view(
            excerpts,
            unreadable=any(read.answer is None for read in reads),
            observed_at=self._clock(),
        )

    async def receipts_period(
        self,
        call: BoundaryCallContext,
        *,
        since: float,
        until: float,
        day_starts: tuple[float, ...] = (),
    ) -> DashboardReceiptPeriod:
        validate_activity_time_bounds(since, until)
        for start, end in pairwise(day_starts):
            validate_activity_time_bounds(start, end)
        if day_starts and (
            len(day_starts) < 2 or day_starts[0] != since or day_starts[-1] != until
        ):
            raise ValueError("Calendar days must span the requested period")
        directory = await self._port.directory(call)
        live = tuple(
            entry
            for entry in directory.entries
            if entry.phase is not ContextProvisioningPhase.DELETING
        )
        self._closed_children.prune(
            frozenset(entry.intent.context_id for entry in live)
        )
        now = self._clock()
        end_active = max(since, min(float(now), until))
        periods: list[ReceiptPeriodFacts] = []
        closed_totals: list[ClosedReceiptTotals] = []
        incomplete = False
        for entry in live:
            owner = entry.intent.context_id
            if self._observers_stopped(owner) is not None:
                incomplete = True
            if entry.intent.layer is AgentRole.CHILD:
                try:
                    outcome = await self._closed_children.get_or_read(
                        owner,
                        accept=lambda cached: (
                            not cached.totals.overlaps(since, until)
                            or (
                                not day_starts
                                and cached.totals.lies_within(since, end_active)
                            )
                        ),
                        read=partial(self._read_period_child, call, owner),
                    )
                except ContextRuntimeUnavailableError:
                    incomplete = True
                    continue
                if isinstance(outcome, ClosedChildFigures):
                    if outcome.totals.overlaps(since, until):
                        closed_totals.append(outcome.totals)
                else:
                    periods.append(outcome)
                continue
            await checkpoint()
            try:
                periods.append(await self._ask(call, owner, ReceiptPeriodFacts.of))
            except ContextRuntimeUnavailableError:
                incomplete = True
        prices = await to_thread.run_sync(self._read_model_prices)
        return await to_thread.run_sync(
            partial(
                receipt_period,
                tuple(periods),
                prices,
                now,
                since=since,
                until=until,
                day_starts=day_starts,
                incomplete=incomplete,
                closed=tuple(closed_totals),
            )
        )

    async def result_page(
        self,
        call: BoundaryCallContext,
        *,
        query: str | None,
        context_id: ContextId | None,
        include_archived: bool,
        limit: int,
        cursor: str | None,
    ) -> DashboardResultPage:
        """The latest version of every result, most recently updated first, a page at a time."""

        rows = await self._rows(call)
        sources = [
            ResultSource(
                item=row.item,
                heads=row.results,
                reclaimed=await self._was_reclaimed(call, row.facts.now),
            )
            for row in rows
            if row.facts is not None
        ]
        page = read_result_page(
            tuple(sources),
            unreadable=len(rows) - len(sources),
            observed_at=self._clock(),
            query=query,
            context_id=context_id,
            include_archived=include_archived,
            limit=limit,
            cursor=cursor,
        )
        return page.model_copy(update={"items": self._with_result_seen(page.items)})

    async def _was_reclaimed(self, call: BoundaryCallContext, now: ContextNow) -> bool:
        """Whether Perdura closed this workspace itself, so a message reopens it."""

        return (
            now.record.layer is AgentRole.WORKSPACE
            and now.record.lifecycle is ContextLifecycle.CLOSED
            and await was_reclaimed(now, partial(self._port.command_receipt, call))
        )

    async def workspace_applications(
        self, call: BoundaryCallContext
    ) -> DashboardApplicationListView:
        """Personal's and each open workspace's own apps, by their Applications read."""

        rows = await self._rows(call)
        owners = tuple(
            row
            for row in rows
            if row.item.layer in {AgentRole.PERSONAL, AgentRole.WORKSPACE}
            and row.item.lifecycle in {ContextLifecycle.OPEN, None}
        )
        read = {
            row.item.context_id: row.facts.now.record
            for row in rows
            if row.facts is not None
        }
        items: list[DashboardContextApplicationView] = []
        for row in owners:
            if row.facts is None:
                continue
            lineage = [row.facts.now.record]
            while (parent := lineage[0].parent_context_id) is not None:
                if parent not in read:
                    raise ContextRuntimeUnavailableError(parent)
                lineage.insert(0, read[parent])
            items.extend(
                self._with_application_seen(
                    await self._port.own_applications(call, tuple(lineage))
                )
            )
        return DashboardApplicationListView(
            observed_at=self._clock(),
            items=tuple(items),
            sources=tuple(row.item for row in owners),
        )

    @_of_one_context
    async def progress(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> DashboardContextProgressView:
        cards = await self._port.pending_requests(call, context_id)
        view, live = await self._ask_masked(
            call,
            context_id,
            partial(progress, cards=cards, observed_at=self._clock()),
        )
        retry = self._provider_retry(context_id, live)
        return view.model_copy(update={"provider_retry": retry})

    @_of_one_context
    async def summary(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> DashboardContextSummaryView:
        ground = await self._ground(call, context_id)
        return await self._ask(call, context_id, partial(summary, ground=ground))

    async def _ground(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ReceiptGround:
        now, _, opened_at = await self._port.read(call, context_id, context_face)
        entry = (await self._port.directory(call)).entry(context_id)
        return ReceiptGround(
            now=self._clock(),
            prices=await to_thread.run_sync(self._read_model_prices),
            created_at=opened_at,
            originating_requests=()
            if entry is None or now.record.layer is not AgentRole.WORKSPACE
            else await self._originating_requests(call, entry),
            agent_opened=entry is not None
            and entry.intent.source_context_id is not None,
            pending=await self._port.pending_requests(call, context_id),
        )

    async def _originating_requests(
        self, call: BoundaryCallContext, entry: ContextDirectoryEntry
    ) -> tuple[DashboardOriginatingRequestView, ...]:
        """What the person wrote to Personal that made it open this workspace."""

        source_id, run_id, operation_id = entry.intent.source_operation_identity
        if entry.phase is not ContextProvisioningPhase.READY or source_id is None:
            return ()
        try:
            return await self._ask(
                call,
                source_id,
                partial(opening_words, operation_id=operation_id, run_id=run_id),
            )
        except ContextRuntimeUnavailableError:
            return ()

    async def _receipts(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> _ReceiptPage:
        ground = await self._ground(call, context_id)
        listed = await self._results.list(call, context_id)
        position, directory = await self._ask(
            call,
            context_id,
            lambda rows: (
                rows.position,
                receipt_directory(rows, ground, listed.items),
            ),
        )
        declared_at, positions = await self._port.receipt_positions(
            call,
            context_id,
            position,
            tuple(
                dict.fromkeys(
                    identity
                    for named in directory.versioned_by.values()
                    for identity in named
                )
            ),
        )
        by_item = {
            item_id: row.model_copy(
                update={
                    "version": max(
                        row.version,
                        declared_at,
                        *(
                            positions.get(identity, 0)
                            for identity in directory.versioned_by[item_id]
                        ),
                    )
                }
            )
            for item_id, row in directory.by_item.items()
        }
        view = directory.view.model_copy(
            update={
                "items": tuple(
                    by_item[row.work_item_id] for row in directory.view.items
                )
            }
        )
        return _ReceiptPage(
            replace(directory, by_item=by_item, view=view), position, positions
        )

    @_of_one_context
    async def workspace_receipts(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        since: float | None = None,
        until: float | None = None,
        include_open: bool = False,
    ) -> DashboardWorkspaceReceipts:
        validate_activity_time_bounds(since, until)
        page = await self._receipts(call, context_id)
        directory, view = page.directory, page.directory.view
        seen = self._dashboard_seen()
        result_seen = self._result_seen_versions(seen)
        if since is None and until is None:
            return view.model_copy(
                update={
                    "items": tuple(
                        self._with_receipt_seen(row, page, seen, result_seen)
                        for row in view.items
                    ),
                    "unassigned_results": self._with_result_seen(
                        view.unassigned_results, seen=result_seen
                    ),
                }
            )
        now = self._clock()
        start = 0.0 if since is None else since
        end = inf if until is None else until
        shown = dict.fromkeys(
            owner for at, owner in directory.event_times if start <= at < end
        )
        shown.update(
            dict.fromkeys(
                owner
                for owner in directory.by_item
                if (measures := directory.measures(owner)) is not None
                and measures.was_at_work(start, end, now)
            )
        )
        if include_open:
            shown.update(dict.fromkeys(directory.open_items))
        within = partial(
            range_summary,
            prices=directory.prices,
            start=start,
            end=end,
            now=float(now),
        )
        return view.model_copy(
            update={
                "items": tuple(
                    self._with_receipt_seen(
                        row.model_copy(
                            update={
                                "summary": within(
                                    row.summary, directory.measures(owner)
                                )
                            }
                        ),
                        page,
                        seen,
                        result_seen,
                    )
                    for owner in shown
                    for row in (directory.by_item[owner],)
                ),
                # The Context's measures inside the range that no item owns.
                "unattributed": within(
                    view.unattributed,
                    None
                    if directory.opening_item is not None
                    else directory.period.unowned,
                ),
                "unassigned_results": (),
            }
        )

    def _with_receipt_seen(
        self,
        row: DashboardReceiptRow,
        page: _ReceiptPage,
        seen: InstanceDashboardSeenState,
        result_seen: Mapping[tuple[ContextId, str], int],
    ) -> DashboardReceiptRow:
        version = seen.seen_version(
            DashboardSeenKind.RECEIPT, row.context_id, row.work_item_id
        )
        return row.model_copy(
            update={
                "results": tuple(
                    result.model_copy(update={"unseen": False})
                    if version is not None
                    and page.positions.get(result.result_id, row.version) <= version
                    else result
                    for result in self._with_result_seen(row.results, seen=result_seen)
                ),
                "unseen": version is None or row.version > version,
            }
        )

    @_of_one_context
    async def item_receipt(
        self, call: BoundaryCallContext, context_id: ContextId, item_id: WorkItemId
    ) -> DashboardItemReceipt:
        page = await self._receipts(call, context_id)
        directory = page.directory
        item = directory.by_item.get(item_id)
        if item is None:
            raise LookupError("Work item has no receipt")
        ends = await self._ask(call, context_id, partial(ends_of, work_item_id=item_id))
        base_facts = await self._receipt_activity.receipt_facts(
            call,
            context_id,
            (
                *(
                    end.terminal_message_id
                    for end in ends
                    if end.position <= page.position
                ),
                *directory.evidence[item_id],
            ),
            high_water=page.position,
        )
        cut_times = tuple(sorted(OccurredAt(fact.recorded_at) for fact in base_facts))
        served = await self._ask(
            call,
            context_id,
            partial(
                served_code_runs,
                work_item_id=None if directory.opening_item == item_id else item_id,
                stopped=item.outcome is DashboardReceiptOutcome.NOT_FINISHED,
                firing_limit=self._receipt_activity.candidate_budget,
                cut_times=cut_times,
            ),
        )
        extra_ids = (
            *served.firing_ids,
            *(() if served.stopped_by is None else (served.stopped_by,)),
        )
        extra_facts = (
            await self._receipt_activity.receipt_facts(
                call,
                context_id,
                extra_ids,
                high_water=page.position,
            )
            if extra_ids
            else ()
        )
        by_fact_id = {fact.message_id: fact for fact in (*base_facts, *extra_facts)}
        facts = tuple(
            sorted(
                by_fact_id.values(),
                key=lambda fact: (fact.recorded_at, fact.source_seq),
            )
        )
        activity, counts = await receipt_code_run_groups(
            facts,
            served.index,
            code_run=lambda identity: self._ask(
                call, context_id, partial(require_code_run, code_run_id=identity)
            ),
            position_of=partial(
                self._receipt_activity.receipt_fact_position, call, context_id
            ),
        )
        return DashboardItemReceipt(
            workspace_title=directory.view.title,
            item=item.model_copy(
                update={
                    "results": self._with_result_seen(item.results),
                    "unseen": self._dashboard_seen().is_unseen(
                        DashboardSeenKind.RECEIPT, context_id, item_id, item.version
                    ),
                }
            ),
            activity=activity,
            code_run_counts=counts,
            event_fire_counts=dict(served.event_fire_counts),
            stopped_run=None
            if served.stopped is None
            else await self._masked(served.stopped.summary),
            cancellation_note=item.cancellation_note,
            compatibility=directory.opening_item == item_id,
        )

    async def work_item(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        work_item_id: WorkItemId,
    ) -> DashboardContextWorkItemDetailView:
        return await self._ask(
            call, context_id, partial(work_item_detail, work_item_id=work_item_id)
        )

    async def personal(self, call: BoundaryCallContext) -> DashboardPersonalContextView:
        directory = await self._port.directory(call)
        owner = directory.personal_context_id
        if owner is None:
            raise LookupError("Personal Context has not been provisioned")
        state, responsible, _ = await self._port.read(call, owner, context_face)
        return DashboardPersonalContextView(
            context_id=owner,
            title=context_display_title(state.record),
            responsible=responsible,
        )

    @_of_one_context
    async def detail(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> DashboardContextDetailView:
        state, responsible, opened_at = await self._port.read(
            call, context_id, context_face
        )
        applications = await self._port.applications(call, state)
        if any(item.context_id != context_id for item in applications):
            raise ValueError("Application projection contains another Context")
        return DashboardContextDetailView(
            context_id=context_id,
            parent_context_id=state.record.parent_context_id,
            layer=state.record.layer,
            title=context_display_title(state.record),
            title_source=state.record.title_source,
            instructions=state.record.instructions,
            lifecycle=state.record.lifecycle,
            revision=state.record.revision,
            cursor=encode_message_log_cursor(state.position),
            observed_at=self._clock(),
            responsible=responsible,
            application_count=len(applications),
            created_at=opened_at,
            workspace_folder=await self._port.workspace_folder(call, context_id),
            reopens_on_message=state.record.lifecycle is ContextLifecycle.CLOSED
            and await was_reclaimed(
                state,
                lambda owner, command_id: self._port.command_receipt(
                    call, owner, command_id
                ),
            ),
        )

    @_of_one_context
    async def applications(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress | None = None,
    ) -> DashboardContextApplicationListView:
        state, inference_id = await self._ask(
            call, context_id, partial(_shown_inference, address=inference_id)
        )
        items = self._with_application_seen(
            await self._port.applications(call, state, inference_id)
        )
        if any(item.context_id != context_id for item in items):
            raise ValueError("Application projection contains another Context")
        if any(item.inference_id != inference_id for item in items):
            raise ValueError("Application projection contains another Inference")
        return DashboardContextApplicationListView(
            context_id=context_id,
            cursor=encode_message_log_cursor(state.position),
            observed_at=self._clock(),
            items=items,
        )

    async def inferences(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> DashboardInferenceListView:
        return await self._ask_masked(
            call,
            context_id,
            partial(inference_list, observed_at=self._clock()),
        )

    async def inference(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress,
    ) -> DashboardInferenceDetailView:
        return await self._ask_masked(
            call,
            context_id,
            partial(
                inference_detail,
                inference_id=inference_id,
                observed_at=self._clock(),
            ),
        )

    async def results(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> DashboardContextResultListView:
        listed = await self._results.list(call, context_id)
        return listed.model_copy(update={"items": self._with_result_seen(listed.items)})

    async def result(
        self, call: BoundaryCallContext, context_id: ContextId, result_id: MessageId
    ) -> DashboardContextResultDetailView:
        detail = await self._results.detail(call, context_id, result_id)
        (submission,) = self._with_result_seen((detail.submission,))
        return detail.model_copy(
            update={
                "submission": submission,
                "versions": self._with_result_seen(detail.versions),
            }
        )

    async def workspace_results(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> DashboardWorkspaceResultListView:
        directory = await self._port.directory(call)
        entries = {entry.intent.context_id: entry for entry in directory.entries}
        if context_id not in entries:
            await self._ask(call, context_id, context_now)
            raise LookupError("Context is absent from the canonical directory")
        ancestry: list[ContextId] = []
        current: ContextId | None = context_id
        while current is not None:
            ancestry.append(current)
            current = entries[current].intent.parent_context_id
        ancestry.reverse()
        root = workspace_of((item, entries[item].intent.layer) for item in ancestry)
        if root is None:
            raise ValueError("Personal Context has no workspace results")
        sources: list[DashboardWorkspaceResultSourceView] = []
        items: list[DashboardContextResultView] = []
        unavailable: list[PublicUnavailableContext] = []
        for owner in (root, *directory.descendant_context_ids(root)):
            if entries[owner].phase is ContextProvisioningPhase.INTENT:
                unavailable.append(context_being_created(entries[owner]))
                continue
            try:
                result = await self._results.list(call, owner)
            except ContextRuntimeUnavailableError as error:
                unavailable.append(
                    await unavailable_context(self._port, call, entries[owner], error)
                )
                continue
            sources.append(
                DashboardWorkspaceResultSourceView(
                    context_id=owner, cursor=result.cursor
                )
            )
            items.extend(result.items)
        items.sort(
            key=lambda item: (item.committed_at, item.context_id, item.result_id),
            reverse=True,
        )
        return DashboardWorkspaceResultListView(
            workspace_context_id=root,
            observed_at=self._clock(),
            sources=tuple(sources),
            items=self._with_result_seen(items),
            unavailable=tuple(unavailable),
        )

    def _result_seen_versions(
        self, seen: InstanceDashboardSeenState | None = None
    ) -> dict[tuple[ContextId, str], int]:
        state = self._dashboard_seen() if seen is None else seen
        return {
            (record.context_id, record.subject): record.version
            for record in state.records
            if record.kind is DashboardSeenKind.RESULT
        }

    def _with_result_seen(
        self,
        results: Iterable[DashboardContextResultView],
        *,
        seen: Mapping[tuple[ContextId, str], int] | None = None,
    ) -> tuple[DashboardContextResultView, ...]:
        versions = self._result_seen_versions() if seen is None else seen
        return tuple(
            result.model_copy(
                update={
                    "unseen": result.version
                    > versions.get(
                        (
                            result.context_id,
                            str(result.series_id or result.work_item_id),
                        ),
                        0,
                    )
                }
            )
            for result in results
        )

    def _with_application_seen(
        self, applications: Iterable[DashboardContextApplicationView]
    ) -> tuple[DashboardContextApplicationView, ...]:
        seen = self._dashboard_seen()
        return tuple(
            application.model_copy(
                update={
                    "unseen": seen.is_unseen(
                        DashboardSeenKind.APPLICATION,
                        application.context_id,
                        str(application.id),
                        application.content_revision,
                    )
                }
            )
            for application in applications
        )

    async def _ask_masked[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], Callable[[Redact], AnswerT]],
    ) -> AnswerT:
        return await self._masked(await self._ask(call, context_id, question))

    async def _masked[AnswerT](self, show: Callable[[Redact], AnswerT]) -> AnswerT:
        """Show what was read, in which a failure is masked before it is shown.

        What to mask is asked for only when a page holds a failure, once for all
        its rows and after their texts were read, so it covers every value they
        hold.
        """

        failed = False

        def noted(_text: str) -> str:
            nonlocal failed
            failed = True
            return ""

        answer = show(noted)
        return show(await self._failure_mask()) if failed else answer

    async def _ask[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        def asked(rows: ContextRows) -> AnswerT:
            if rows.context.context_id != context_id:
                raise ValueError("Navigation read returned another Context")
            return question(rows)

        return await self._port.read(call, context_id, asked)
