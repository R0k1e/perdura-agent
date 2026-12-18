"""Authorized native navigation over Context current state and canonical evidence."""

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from functools import partial
from itertools import pairwise
from typing import Protocol

from anyio import Lock, to_thread
from anyio.lowlevel import checkpoint
from perdura.abi.context import ContextGoalStatus, ContextLifecycle
from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    EventOperationOrigin,
    OperationPhase,
)
from perdura.abi.notice.message import Message, MessageAuthority
from perdura.abi.observability import ContextUnavailableCause
from perdura.abi.plugin.events import (
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    SpawnActionSpec,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.provider import CostBasis
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticRecord,
)
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.communication_message import AWAIT_MESSAGE_REPLY
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.channel_use_cases import (
    channel_attention,
    endpoint_identity,
    reader_endpoints,
)
from perdura.app.context_activity_queries import ContextActivityQueries
from perdura.app.context_actor_access import (
    ContextRuntimeUnavailableError,
)
from perdura.app.context_delivery_page import DeliverySource, delivery_page
from perdura.app.context_receipt_period import (
    ReceiptMeasures,
    ReceiptPeriodFacts,
    receipt_period,
)
from perdura.app.context_receipt_projection import (
    ReceiptStepIndex,
    opening_receipt_item,
    read_receipt_spawn_subscriptions,
    receipt_outcome,
    receipt_spawn_subscriptions,
    receipt_step_groups,
)
from perdura.app.context_result_page import ResultSource, read_result_page
from perdura.app.context_result_queries import (
    ContextResultQueries,
    published_result_view,
)
from perdura.app.model_failure_view import dashboard_model_failure
from perdura.app.receipt_buckets import ReceiptBuckets
from perdura.app.receipt_work_history import ReceiptWorkHistory
from perdura.app.reclaimed_workspace_reopening import was_reclaimed
from perdura.app.step_projection import work_item_activities, work_item_step_index
from perdura.app.work_item_accounting import (
    WorkItemAccounting,
    project_work_item_accounting,
)
from perdura.contracts.dashboard.activity import (
    DashboardWorkActivityItem,
    validate_activity_time_bounds,
)
from perdura.contracts.dashboard.contexts import (
    DashboardApplicationListView,
    DashboardAttentionView,
    DashboardCodeExecutionView,
    DashboardCodeWait,
    DashboardContextAlertView,
    DashboardContextApplicationListView,
    DashboardContextApplicationView,
    DashboardContextAvailability,
    DashboardContextContinuationView,
    DashboardContextDetailView,
    DashboardContextDirectoryItemView,
    DashboardContextDirectoryView,
    DashboardContextEvidenceRefView,
    DashboardContextPlanCountsView,
    DashboardContextProgressView,
    DashboardContextRequestView,
    DashboardContextResultDetailView,
    DashboardContextResultListView,
    DashboardContextResultView,
    DashboardContextSummaryView,
    DashboardContextWorkItemView,
    DashboardContextWorkPhase,
    DashboardContextWorkWaitView,
    DashboardFiringsHeldUntil,
    DashboardJobCostBasis,
    DashboardOriginatingRequestView,
    DashboardPersonalContextView,
    DashboardProviderRetryView,
    DashboardResponsibleBindingView,
    DashboardUnreadLocationView,
    DashboardWorkspaceFolderView,
    DashboardWorkspaceResultListView,
    DashboardWorkspaceResultSourceView,
)
from perdura.contracts.dashboard.deliveries import DashboardDeliveryPage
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
from perdura.contracts.dashboard.run_configuration import (
    DashboardRunConfigurationView,
    DashboardRunPermissionSnapshotView,
    DashboardRunPluginSnapshotView,
    DashboardRunSecretSnapshotView,
    DashboardRunSettingOriginView,
)
from perdura.contracts.dashboard.runs import (
    DashboardRunDetailView,
    DashboardRunFailureCause,
    DashboardRunListView,
    DashboardRunNamingUsageView,
    DashboardRunSummaryView,
    DashboardStepRef,
)
from perdura.contracts.dashboard.work_items import (
    DashboardContextWorkItemDetailView,
    DashboardPersonalDelegationView,
    DashboardWorkItemRefView,
)
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.kernel.communication.attention_queries import (
    CommunicationAttentionSummary,
    DeliveredMessages,
    delivered_messages_for_reader,
    unread_alerts_for_reader,
)
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    InteractionRequestContent,
    MessageAddressing,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.queries import (
    interaction_response_for,
    message_by_id,
)
from perdura.kernel.communication.read_index import communication_index
from perdura.kernel.context.display_title import context_display_title
from perdura.kernel.context.events.projections import (
    next_agent_timer_fire_at,
    next_fire_at_for_subscription,
)
from perdura.kernel.context.goal_status import (
    context_goal_status,
    run_needing_attention,
)
from perdura.kernel.context.messages import CONTEXT_OPENED, ContextOpened
from perdura.kernel.context.scheduling.models import SchedulePhase, SchedulePurpose
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.context.wake_decision import event_firings_held
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase
from perdura.kernel.context.work.wait import MessageWorkWait
from perdura.kernel.context.workspace import workspace_of
from perdura.kernel.context.workspace_handoff import WorkspaceHandoff
from perdura.kernel.delivery.attention import unread_failed_sends
from perdura.kernel.execution.agent_projection import message_preview_text
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.execution.usage import (
    JobSpend,
    ModelPrices,
    job_spend,
    step_execution_ms,
    step_inference_ms,
    summarize_spend,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.dashboard_seen import InstanceDashboardSeenState
from perdura.kernel.messaging.message_log import CommandCommitReceipt
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.display_name import RunDisplay, run_display, run_displays
from perdura.kernel.run.failure import RunFailureClaimOrigin
from perdura.kernel.run.models import RunNameRecord, RunRecord
from perdura.kernel.run.projections import StepProjectionFacts
from perdura.kernel.syscall.recorded_prompt import state_prompt_namespace
from perdura.primitive.dashboard_seen import DashboardSeenKind
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    WorkItemId,
)
from perdura.primitive.text import clip_cell

_DEADLINE_PURPOSES = frozenset(
    {SchedulePurpose.WORK_DEADLINE, SchedulePurpose.SUSPEND_DEADLINE}
)


_ACTIVE_OR_PAUSED_PHASES = frozenset(
    {
        RunPhase.QUEUED,
        RunPhase.RUNNING,
        RunPhase.PAUSING,
        RunPhase.PAUSED,
        RunPhase.CANCELLING,
    }
)


def _code_execution(state: ContextState) -> DashboardCodeExecutionView | None:
    queue = state.code_runs
    if not queue.pending:
        return None
    running = {claim.claim_id for claim in queue.running}
    waits: set[DashboardCodeWait] = set()
    if running:
        current = state.current_operations
        for operation in current.operations:
            if (
                operation.phase is not OperationPhase.EXECUTING
                or not isinstance(operation.origin, CodeRunOperationOrigin)
                or operation.origin.claim_message_id not in running
            ):
                continue
            if operation.request.name == AWAIT_MESSAGE_REPLY:
                waits.add(DashboardCodeWait.REPLY)
            elif operation.request.name == "work.await_completion":
                waits.add(DashboardCodeWait.WORK_ITEM)
            elif operation.request.name == "operation.result.read":
                arguments = operation.request.arguments
                if (
                    not isinstance(arguments, dict)
                    or arguments.get("settle_seconds") == 0
                ):
                    continue
                identity = arguments.get("operation_id")
                target = (
                    current.get(OperationId(identity))
                    if isinstance(identity, str)
                    else None
                )
                waits.add(
                    DashboardCodeWait.DOWNLOAD
                    if target is not None and target.request.name == "web.download"
                    else DashboardCodeWait.OPERATION
                )
    return DashboardCodeExecutionView(
        active=bool(running),
        queued=len(queue.pending) - len(running),
        waits=tuple(sorted(waits)),
    )


def _waits_only_for_reply(state: ContextState) -> bool:
    """Whether the Agent is parked with nothing to await but someone speaking.

    The one rule every Dashboard surface reads an idle Agent from. A parked Run
    awaits something only when it holds an active wait on more than a reply, an
    Event subscription the Agent registered, a pending deadline or an operation
    still in flight; a bare park, or one on a Message wait with no condition, is
    a conversation waiting for someone to speak.
    """

    # Any parked Run is the park: a Run that settled after it does not undo it,
    # and a Run still active or paused is not a wait for someone to speak.
    phases = {run.phase for run in state.runs}
    if RunPhase.WAITING not in phases or phases & _ACTIVE_OR_PAUSED_PHASES:
        return False
    for item in state.work.items:
        wait = item.active_wait.wait if item.active_wait else None
        if wait is not None and not (
            isinstance(wait, MessageWorkWait)
            and wait.deadline_at is None
            and all(match.cel_condition is None for match in wait.matches)
        ):
            return False
    if any(
        record.status is EventSubscriptionStatus.ACTIVE
        and record.subscription.origin is EventSubscriptionOrigin.AGENT
        for record in state.events.subscriptions
    ):
        return False
    if any(
        schedule.phase is SchedulePhase.PENDING
        and schedule.purpose in _DEADLINE_PURPOSES
        for schedule in state.schedules.schedules
    ):
        return False
    # Every unsettled Operation is current state, so a Context whose history
    # is not loaded answers the same.
    return all(
        operation.phase is OperationPhase.SETTLED
        for operation in state.current_operations.operations
    )


def _first_unread(
    state: ContextState,
    attention: Mapping[ChannelId, CommunicationAttentionSummary],
) -> DashboardUnreadLocationView | None:
    """The earliest of the Channels' first unread Messages, in Message order."""

    index = communication_index(state.communication)
    positions = [
        position
        for summary in attention.values()
        if summary.first_unread_info_message_id is not None
        and (position := index.position(summary.first_unread_info_message_id))
        is not None
    ]
    if not positions:
        return None
    first = index.messages[min(positions)]
    return DashboardUnreadLocationView(
        channel_id=first.channel_id, message_id=first.message_id
    )


def _message_start(message: PostedCommunicationMessage) -> str:
    return " ".join(message_preview_text(message).split())[:120]


def _latest_unread_excerpt(
    state: ContextState,
    attention: Mapping[ChannelId, CommunicationAttentionSummary],
) -> str | None:
    index = communication_index(state.communication)
    positions = [
        position
        for summary in attention.values()
        if summary.latest_unread_info_message_id is not None
        and (position := index.position(summary.latest_unread_info_message_id))
        is not None
    ]
    return None if not positions else _message_start(index.messages[max(positions)])


def _active_seconds(
    state: ContextState,
    now: float,
    elapsed: float | None,
    *,
    include_scheduled: bool = True,
) -> float:
    """Wall time the Steps spent executing, never beyond the job's elapsed time.

    A settled Step counts its measured inference and execution time, the two
    figures its own duration is made of; a Step with neither measured counts
    nothing. A Step still running counts the time since it started. The
    elapsed bound only matters if recorded clocks disagree.
    """

    shell_spans = [
        (float(span.started_at), float(span.started_at) + span.seconds)
        for operation in state.operations.operations
        if include_scheduled
        and isinstance(operation.origin, EventOperationOrigin)
        and (span := operation.shell_execution) is not None
    ]
    step_spans = []
    total = 0.0
    for step in state.steps:
        if step.terminal is None:
            seconds = max(0.0, now - step.started_at)
        else:
            measured = (
                step_inference_ms(state, step.step_id),
                step_execution_ms(step),
            )
            seconds = sum(ms for ms in measured if ms is not None) / 1000
        total += seconds
        if shell_spans and seconds > 0:
            step_spans.append(
                (float(step.started_at), float(step.started_at) + seconds)
            )
    if shell_spans:
        total = _union_length([*shell_spans, *step_spans])
    return total if elapsed is None else min(total, elapsed)


def _union_length(spans: list[tuple[float, float]]) -> float:
    """Total length covered by the spans, counting overlaps once."""

    total = 0.0
    covered_to: float | None = None
    for start, end in sorted(spans):
        if covered_to is None or start > covered_to:
            total += end - start
            covered_to = end
        elif end > covered_to:
            total += end - covered_to
            covered_to = end
    return total


class ContextDashboardReadPort(Protocol):
    async def message(
        self, call: BoundaryCallContext, context_id: ContextId, message_id: MessageId
    ) -> Message: ...
    async def directory(self, call: BoundaryCallContext) -> ContextDirectory: ...
    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...
    async def current(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        """Current state; a `CurrentContextState` until history is loaded."""
        ...

    async def applications(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        run_id: RunId | None = None,
        *,
        owned_only: bool = False,
    ) -> tuple[DashboardContextApplicationView, ...]: ...
    async def pending_requests(
        self, call: BoundaryCallContext, state: ContextState
    ) -> tuple[PostedCommunicationMessage, ...]: ...
    async def workspace_folder(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> DashboardWorkspaceFolderView | None: ...
    async def command_receipt(
        self, call: BoundaryCallContext, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...
    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None:
        """The current title its store records, read without its owner.

        None when the store cannot be read either.
        """
        ...


@dataclass(frozen=True)
class _DirectoryRow:
    item: DashboardContextDirectoryItemView
    state: ContextState | None
    pending_requests: tuple[DashboardContextRequestView, ...] = ()
    alerts: tuple[DashboardContextAlertView, ...] = ()
    submissions: tuple[DashboardContextResultView, ...] = ()
    request_sources: tuple[PostedCommunicationMessage, ...] = ()
    failed_runs: tuple[DashboardRunSummaryView, ...] = ()
    deliveries: DeliveredMessages | None = None
    period: ReceiptPeriodFacts | None = None
    # Perdura reclaimed this closed workspace; a message reopens it.
    reclaimed: bool = False


def _work_step_refs(
    state: ContextState,
) -> dict[WorkItemId, tuple[DashboardStepRef, ...]]:
    return {
        identity: tuple(
            DashboardStepRef(
                context_id=step.context_id, run_id=step.run_id, step_id=step.step_id
            )
            for step in associated
        )
        for identity, associated in work_item_step_index(state).items()
    }


def _progress_run_ids(state: ContextState) -> set[RunId]:
    # The views use the newest admission, phase representatives, and the
    # latest settlement time. Keep the last committed admission for streams.
    newest_by_phase: dict[RunPhase, RunRecord] = {}
    latest_settlement: RunRecord | None = None
    for run in reversed(state.runs):
        current = newest_by_phase.get(run.phase)
        if current is None or (
            run.admitted_at is not None
            and (current.admitted_at is None or run.admitted_at > current.admitted_at)
        ):
            newest_by_phase[run.phase] = run
        if run.settled_at is not None and (
            latest_settlement is None
            or latest_settlement.settled_at is None
            or run.settled_at > latest_settlement.settled_at
        ):
            latest_settlement = run
    selected = {run.invocation.run_id for run in newest_by_phase.values()}
    if state.runs:
        selected.add(state.runs[-1].invocation.run_id)
    if latest_settlement is not None:
        selected.add(latest_settlement.invocation.run_id)
    return selected


def _receipt_question_seconds(
    state: ContextState,
    requests: list[PostedCommunicationMessage],
    pending: set[MessageId],
    start: float,
    end: float,
) -> float:
    spans: list[tuple[float, float]] = []
    for request in requests:
        response = interaction_response_for(state.communication, request.message_id)
        if response is None and request.message_id not in pending:
            continue
        until = min(end, end if response is None else response.occurred_at)
        since = max(start, request.occurred_at)
        if since < until:
            spans.append((since, until))
    return _union_length(spans)


def _cost_basis(spend: JobSpend) -> DashboardJobCostBasis:
    if spend.total_cost is None:
        return DashboardJobCostBasis.UNKNOWN
    if spend.includes_subscription:
        return DashboardJobCostBasis.SUBSCRIPTION
    if spend.cost_basis is CostBasis.ESTIMATED:
        return DashboardJobCostBasis.ESTIMATED
    return DashboardJobCostBasis.BILLED


def _bucket_summary(
    base: DashboardContextSummaryView,
    *,
    elapsed: float | None = 0.0,
    active: float = 0.0,
    steps: int = 0,
    spend: JobSpend | None = None,
    created: OccurredAt | None = None,
    outcome_at: OccurredAt | None = None,
    requests: tuple[DashboardOriginatingRequestView, ...] = (),
    asked: int = 0,
    pending: int = 0,
    waiting: float = 0,
    goal_status: ContextGoalStatus = ContextGoalStatus.PENDING,
) -> DashboardContextSummaryView:
    return DashboardContextSummaryView(
        context_id=base.context_id,
        cursor=base.cursor,
        observed_at=base.observed_at,
        goal_status=goal_status,
        created_at=created,
        originating_requests=requests,
        outcome_at=outcome_at,
        elapsed_seconds=elapsed,
        waiting_on_person_seconds=waiting,
        active_seconds=active,
        step_count=steps,
        request_count=asked,
        open_request_count=pending,
        input_tokens=0 if spend is None else spend.usage.input_tokens or 0,
        output_tokens=0 if spend is None else spend.usage.output_tokens or 0,
        cost_basis=DashboardJobCostBasis.UNKNOWN
        if spend is None
        else _cost_basis(spend),
        cost=None if spend is None else spend.total_cost,
    )


@dataclass(frozen=True)
class _ReceiptDirectory:
    state: ContextState
    prices: ModelPrices
    period: ReceiptPeriodFacts
    view: DashboardWorkspaceReceipts
    opening_item: WorkItemId | None
    by_item: dict[WorkItemId, DashboardReceiptRow]
    messages: dict[WorkItemId, tuple[MessageId, ...]]
    cancellation_notes: dict[WorkItemId, str]
    event_times: tuple[tuple[OccurredAt, WorkItemId], ...]
    open_items: tuple[WorkItemId, ...]
    result_positions: dict[MessageId, int]


class ContextDashboardQueries:
    def __init__(
        self,
        port: ContextDashboardReadPort,
        *,
        clock: Callable[[], OccurredAt],
        result_queries: ContextResultQueries,
        work_handoffs: Callable[
            [ContextId, ContextId, frozenset[MessageId]],
            Awaitable[tuple[tuple[WorkspaceHandoff, WorkItemRecord], ...]],
        ]
        | None = None,
        activity_queries: ContextActivityQueries | None = None,
        read_operation: Callable[
            [BoundaryCallContext, ContextId, OperationId],
            Awaitable[NativeOperationRecord | None],
        ]
        | None = None,
        read_step: Callable[
            [BoundaryCallContext, ContextId, StepId], Awaitable[StepProjectionFacts]
        ]
        | None = None,
        receipt_work: Callable[
            [BoundaryCallContext, ContextState], Awaitable[ReceiptWorkHistory | None]
        ]
        | None = None,
        receipt_buckets: Callable[
            [BoundaryCallContext, ContextState],
            Awaitable[ReceiptBuckets | None],
        ]
        | None = None,
        receipt_positions: Callable[
            [BoundaryCallContext, ContextState, tuple[MessageId, ...]],
            Awaitable[dict[MessageId, int]],
        ]
        | None = None,
        observers_stopped: Callable[[ContextId], str | None] = lambda _context: None,
        dashboard_seen: Callable[
            [], InstanceDashboardSeenState
        ] = InstanceDashboardSeenState,
        read_model_prices: Callable[[], ModelPrices] = ModelPrices,
        redact_failure: Callable[[str], str] = lambda text: text,
        step_diagnostic: Callable[
            [ContextId, RunId, StepId], RuntimeDiagnosticRecord | None
        ] = lambda _context, _run, _step: None,
    ) -> None:
        self._port = port
        self._clock = clock
        self._results = result_queries
        self._work_handoffs = work_handoffs
        self._receipt_activity = activity_queries
        self._read_operation = read_operation
        self._read_step = read_step
        self._receipt_work = receipt_work
        self._receipt_buckets = receipt_buckets
        self._receipt_positions = receipt_positions
        self._receipt_lock = Lock()
        self._receipt_rows: dict[ContextId, _ReceiptDirectory] = {}
        self._observers_stopped = observers_stopped
        self._dashboard_seen = dashboard_seen
        self._read_model_prices = read_model_prices
        self._redact_failure = redact_failure
        self._step_diagnostic = step_diagnostic
        self._row_lock = Lock()
        self._rows: dict[ContextId, _DirectoryRow] = {}
        self._home_records: dict[ContextId, tuple[ContextState, DashboardHomeWork]] = {}

    async def directory(
        self, call: BoundaryCallContext
    ) -> DashboardContextDirectoryView:
        rows = await self._directory_rows(call)
        return DashboardContextDirectoryView(
            observed_at=self._clock(), items=tuple(row.item for row in rows)
        )

    async def workspaces(
        self, call: BoundaryCallContext, *, include_home: bool = False
    ) -> DashboardWorkspaceDirectoryView:
        rows = await self._directory_rows(call)
        children: dict[ContextId, list[ContextId]] = {}
        for row in rows:
            parent = row.item.parent_context_id
            if row.item.layer is AgentRole.CHILD and parent is not None:
                children.setdefault(parent, []).append(row.item.context_id)
        workspaces: list[DashboardContextDirectoryItemView] = []
        for row in rows:
            if row.item.layer is not AgentRole.WORKSPACE:
                continue
            descendants = list(children.get(row.item.context_id, ()))
            for descendant in descendants:
                descendants.extend(children.get(descendant, ()))
            workspaces.append(
                row.item.model_copy(
                    update={"descendant_context_ids": tuple(descendants)}
                )
            )
        now = self._clock()
        if not include_home:
            return DashboardWorkspaceDirectoryView(
                observed_at=now, items=tuple(workspaces)
            )
        prices = await to_thread.run_sync(self._read_model_prices)
        by_owner = {row.item.context_id: row for row in rows}
        sources = {
            workspace.context_id: tuple(
                by_owner[owner]
                for owner in (
                    workspace.context_id,
                    *(workspace.descendant_context_ids or ()),
                )
                if by_owner[owner].item.lifecycle is ContextLifecycle.OPEN
                and by_owner[owner].item.availability
                is DashboardContextAvailability.AVAILABLE
            )
            for workspace in workspaces
            if workspace.lifecycle is ContextLifecycle.OPEN
        }
        if sources:
            totals = await to_thread.run_sync(self._home_totals, sources, prices, now)
        else:
            totals = {}
        home = []
        for owner, group in sources.items():
            if group:
                home.append(
                    await self._home_workspace(call, owner, group, totals[owner])
                )
        return DashboardWorkspaceDirectoryView(
            observed_at=now, items=tuple(workspaces), home=tuple(home)
        )

    @staticmethod
    def _home_totals(
        sources: dict[ContextId, tuple[_DirectoryRow, ...]],
        prices: ModelPrices,
        now: OccurredAt,
    ) -> dict[ContextId, DashboardReceiptPeriod]:
        return {
            owner: receipt_period(
                tuple(row.period for row in group if row.period is not None),
                prices,
                now,
                since=0,
                until=float(now),
                day_starts=(),
                incomplete=any(row.period is None for row in group),
            )
            for owner, group in sources.items()
        }

    async def _home_workspace(
        self,
        call: BoundaryCallContext,
        owner: ContextId,
        sources: tuple[_DirectoryRow, ...],
        totals: DashboardReceiptPeriod,
    ) -> DashboardHomeWorkspace:
        active = False
        selected: tuple[ContextState, WorkItemRecord] | None = None
        triggers: list[DashboardContextContinuationView] = []
        updated: list[OccurredAt] = []
        for row in sources:
            state = row.state
            if state is None:
                continue
            triggers.extend(
                condition
                for condition in self._continuation_conditions(state)
                if condition.next_fire_at is not None
            )
            recent = state.current_steps[-1] if state.current_steps else None
            running = not state.record.paused and any(
                run.phase in (RunPhase.QUEUED, RunPhase.RUNNING, RunPhase.PAUSING)
                for run in state.open_runs()
            )
            active |= running
            for at in (
                row.item.created_at,
                row.item.latest_step_activity_at,
                state.record.control_occurred_at,
                state.communication.messages[-1].occurred_at
                if state.communication.messages
                else None,
                OccurredAt(last_recorded)
                if row.period is not None
                and (last_recorded := row.period.latest_recorded_at) is not None
                else None,
            ):
                if at is not None:
                    updated.append(at)
            if (
                not running
                and row.item.waits_only_for_reply
                and not state.work.waiting_items()
            ):
                continue
            for item in state.work.open_items(state.record.context_id):
                scoped = (
                    state.find_step(item.activity_step_ids[-1])
                    if item.activity_step_ids
                    else None
                )
                if recent is not None and item.work_item_id in recent.work_item_ids:
                    scoped = recent
                outcome = receipt_outcome(state, item, scoped, 0)
                if outcome in (
                    DashboardReceiptOutcome.RUNNING,
                    DashboardReceiptOutcome.WAITING,
                ):
                    selected = selected or (state, item)
        work = None
        if selected is not None and not any(row.pending_requests for row in sources):
            state, item = selected
            work = await self._home_work(call, state, item)
        return DashboardHomeWorkspace(
            context_id=owner,
            updated_at=max(updated, default=None),
            totals=totals,
            working=active or selected is not None,
            work=work,
            triggers=tuple(triggers),
        )

    async def _home_work(
        self, call: BoundaryCallContext, state: ContextState, item: WorkItemRecord
    ) -> DashboardHomeWork:
        owner = state.record.context_id
        cached = self._home_records.get(owner)
        if (
            cached is not None
            and cached[0] is state
            and cached[1].work_item_id == item.work_item_id
        ):
            return cached[1]
        activity: tuple[DashboardWorkActivityItem, ...] = ()
        if self._receipt_activity is not None:
            work_history = await self._read_receipt_work(call, state)
            if work_history is not None:
                activity = await self._home_activity(call, state, item, work_history)
        work = DashboardHomeWork(
            context_id=owner,
            work_item_id=item.work_item_id,
            goal=item.goal,
            activity=activity,
            step_counts={},
        )
        self._home_records[owner] = state, work
        return work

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
                continue
            rows.extend(
                DashboardPersonalDelegationView(
                    request_message_id=handoff.dashboard_request_id,
                    workspace_id=handoff.workspace_context_id,
                    work_item_id=item.work_item_id,
                    goal=item.goal,
                    phase=DashboardContextWorkPhase(item.phase.value),
                )
                for handoff, item in work
            )
        return tuple(rows)

    async def _home_activity(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        item: WorkItemRecord,
        history: ReceiptWorkHistory,
    ) -> tuple[DashboardWorkActivityItem, ...]:
        owner = item.work_item_id
        recorded = next(
            (entry for entry in history.items if entry.item_id == owner), None
        )
        kept = (
            ()
            if recorded is None
            else tuple(activity.positioned() for activity in recorded.recent_activity)
        )
        single_opening = (
            len(state.work.items) == 1 and state.record.layer is AgentRole.WORKSPACE
        )
        spawning = any(
            isinstance(event.subscription.action, SpawnActionSpec)
            for event in state.events.subscriptions
        )
        source = state
        read_step = None
        if isinstance(state, CurrentContextState):
            if self._read_step is None or self._read_operation is None:
                source = await self._snapshot(call, state.record.context_id)
            else:
                read_step = partial(self._read_step, call, state.record.context_id)
        identities: list[MessageId] = []
        opening = None
        if single_opening:
            opening = await opening_receipt_item(
                source,
                opening_words=await self._originating_requests(call, source),
                opened_at=await self._created_at(call, source, kept=history),
                goal_revised=history.goal_revised,
                read_step=read_step,
            )
        questions = (await self._receipt_questions(source, opening, read_step)).get(
            owner, ()
        )
        latest_question = max(
            questions, key=lambda message: message.occurred_at, default=None
        )
        if latest_question is not None:
            identities.append(latest_question.message_id)
        responses = (
            response
            for question in questions
            if (
                response := interaction_response_for(
                    source.communication, question.message_id
                )
            )
            is not None
        )
        latest_response = max(
            responses, key=lambda message: message.occurred_at, default=None
        )
        if latest_response is not None:
            identities.append(latest_response.message_id)
        publications = (
            publication
            for publication in source.results.versions
            if publication.work_item_id == owner
        )
        result = max(
            publications, key=lambda version: version.occurred_at, default=None
        )
        if result is not None:
            identities.append(result.ref.version_id)
        if spawning:
            spawns = (
                await read_receipt_spawn_subscriptions(
                    source,
                    owner,
                    partial(self._read_operation, call, source.record.context_id),
                    read_step,
                )
                if read_step is not None and self._read_operation is not None
                else receipt_spawn_subscriptions(source, owner)
            )
            identities.extend(
                event.last_fired_message_id
                for event in source.events.subscriptions
                if event.subscription.subscription_id in spawns
                and event.last_fired_message_id is not None
            )
        return await self._receipt_activity_queries().receipt_facts(
            call,
            source,
            tuple(identities),
            frozenset(),
            kept=kept,
            read_operation=self._read_operation,
        )

    @staticmethod
    async def _receipt_questions(
        state: ContextState,
        opening_item: WorkItemId | None,
        read_step: Callable[[StepId], Awaitable[StepProjectionFacts]] | None = None,
    ) -> defaultdict[WorkItemId | None, list[PostedCommunicationMessage]]:
        waiting_for = {
            match.reply_to: item.work_item_id
            for item in state.work.items
            if item.active_wait is not None
            and isinstance(item.active_wait.wait, MessageWorkWait)
            for match in item.active_wait.wait.matches
            if match.reply_to is not None
        }
        asked: defaultdict[WorkItemId | None, list[PostedCommunicationMessage]] = (
            defaultdict(list)
        )
        context_id = state.record.context_id
        for message in state.communication.messages:
            if not isinstance(message.content, InteractionRequestContent):
                continue
            owner = opening_item or waiting_for.get(message.message_id)
            origin = message.origin
            if owner is None and origin is not None and origin.context_id == context_id:
                step = (
                    state.find_step(origin.step_id)
                    if read_step is None
                    else await read_step(origin.step_id)
                )
                if step is not None and len(step.work_item_ids) == 1:
                    owner = step.work_item_ids[0]
            asked[owner].append(message)
        return asked

    async def _directory_rows(
        self, call: BoundaryCallContext
    ) -> tuple[_DirectoryRow, ...]:
        async with self._row_lock:
            return await self._read_directory_rows(call)

    async def _read_directory_rows(
        self, call: BoundaryCallContext
    ) -> tuple[_DirectoryRow, ...]:
        directory = await self._port.directory(call)
        owners = {
            entry.intent.context_id
            for entry in directory.entries
            if entry.phase is ContextProvisioningPhase.READY
        }
        self._rows = {
            owner: row for owner, row in self._rows.items() if owner in owners
        }
        self._home_records = {
            owner: record
            for owner, record in self._home_records.items()
            if owner in owners
        }
        items: list[_DirectoryRow] = []
        for entry in directory.entries:
            await checkpoint()
            owner = entry.intent.context_id
            if entry.phase is ContextProvisioningPhase.DELETING:
                continue
            try:
                # Kept receipt totals let a row read current state only;
                # without them the row rebuilds its totals from history.
                state = await (
                    self._snapshot if self._receipt_buckets is None else self._current
                )(call, owner)
                requests = await self._port.pending_requests(call, state)
                cached = self._rows.get(owner)
                if (
                    cached is not None
                    and cached.state is not None
                    and cached.state.log_position == state.log_position
                    and cached.request_sources == requests
                ):
                    row = cached
                else:
                    self._home_records.pop(owner, None)
                    row = await self._available_directory_row(call, state, requests)
                    self._rows[owner] = row
            except ContextRuntimeUnavailableError as error:
                self._rows.pop(owner, None)
                self._home_records.pop(owner, None)
                inherited = error.context_id != owner
                items.append(
                    _DirectoryRow(
                        item=DashboardContextDirectoryItemView(
                            context_id=owner,
                            parent_context_id=entry.intent.parent_context_id,
                            layer=entry.intent.layer,
                            # Its owner cannot serve; its stored current
                            # record may still name it.
                            title=await self._port.stored_title(call, owner),
                            goal=None,
                            lifecycle=None,
                            revision=None,
                            availability=DashboardContextAvailability.UNAVAILABLE,
                            unavailable_reason="Context current state is unavailable",
                            unavailable_context_id=error.context_id,
                            unavailable_cause=(
                                ContextUnavailableCause.PARENT_UNAVAILABLE
                                if inherited
                                else error.cause
                            ),
                            unavailable_failure=None if inherited else error.failure,
                            unavailable_plugins=() if inherited else error.plugins,
                        ),
                        state=None,
                    )
                )
                continue
            items.append(
                self._stating_provider_retry(self._stating_stopped_observers(row))
            )
        return tuple(items)

    def _stating_provider_retry(self, row: _DirectoryRow) -> _DirectoryRow:
        """State the retry a row's live Step waits on, leaving the cache as it is.

        A retried model request commits nothing, so a row cached at the same
        log position cannot carry it.
        """

        retry = None if row.state is None else self._provider_retry(row.state)
        if retry is None:
            return row
        return replace(row, item=row.item.model_copy(update={"provider_retry": retry}))

    def _stating_stopped_observers(self, row: _DirectoryRow) -> _DirectoryRow:
        """Mark a row whose Context can no longer be woken, leaving the cache as it is.

        This fact is not in the Context log, so a cached row cannot carry it.
        """

        reason = self._observers_stopped(row.item.context_id)
        if reason is None:
            return row
        return replace(
            row,
            item=row.item.model_copy(
                update={
                    "availability": DashboardContextAvailability.UNAVAILABLE,
                    "unavailable_reason": reason,
                }
            ),
        )

    async def _available_directory_row(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        requests: tuple[PostedCommunicationMessage, ...],
    ) -> _DirectoryRow:
        submissions = (await self._results.list_snapshot(call, state)).items
        kept_work = (
            None
            if self._receipt_work is None or state.record.opened_message_id is None
            else await self._receipt_work(call, state)
        )
        created_at = await self._created_at(call, state, kept=kept_work)
        kept_buckets = (
            None
            if self._receipt_buckets is None
            else await self._receipt_buckets(call, state)
        )
        # The reclaim receipt commits before the workspace closes, so a row
        # cached at the same log position keeps this answer.
        reclaimed = (
            state.record.layer is AgentRole.WORKSPACE
            and state.record.lifecycle is ContextLifecycle.CLOSED
            and await was_reclaimed(
                state,
                lambda owner, command_id: self._port.command_receipt(
                    call, owner, command_id
                ),
            )
        )
        row = await to_thread.run_sync(
            self._project_directory_row,
            state,
            requests,
            submissions,
            created_at,
            kept_buckets,
        )
        return replace(row, reclaimed=reclaimed)

    def _project_directory_row(
        self,
        state: ContextState,
        requests: tuple[PostedCommunicationMessage, ...],
        submissions: tuple[DashboardContextResultView, ...],
        created_at: OccurredAt | None,
        kept_buckets: ReceiptBuckets | None,
    ) -> _DirectoryRow:
        owner = state.record.context_id
        period = (
            None
            if self._receipt_buckets is not None and kept_buckets is None
            else ReceiptPeriodFacts.from_state(state, kept_buckets)
        )
        pending_requests = self._project_pending_requests(state, requests)
        latest = state.runs[-1] if state.runs else None
        latest_run = (
            None
            if latest is None
            else self._run_summary(latest, run_display(state, latest))
        )
        failed_runs = (
            ()
            if latest_run is None or run_needing_attention(state) is None
            else (latest_run,)
        )
        attention = channel_attention(state, requests)
        contextual_preview = (
            min(pending_requests, key=lambda request: str(request.message_id))
            if pending_requests
            else max(
                submissions,
                key=lambda submission: (
                    submission.committed_at,
                    str(submission.result_id),
                ),
                default=None,
            )
        )
        return _DirectoryRow(
            item=DashboardContextDirectoryItemView(
                context_id=owner,
                parent_context_id=state.record.parent_context_id,
                layer=state.record.layer,
                title=context_display_title(state.record),
                title_is_fallback=state.record.title is None,
                goal=state.record.goal,
                lifecycle=state.record.lifecycle,
                revision=state.record.revision,
                availability=DashboardContextAvailability.AVAILABLE,
                created_at=created_at,
                latest_step_activity_at=max(
                    (
                        step.terminal_at
                        if step.terminal_at is not None
                        else step.started_at
                        # Each Run's latest Step is current state and the
                        # latest of its Steps.
                        for step in state.current_steps
                    ),
                    default=None,
                )
                if period is None
                else period.latest_step_at,
                cursor=encode_message_log_cursor(state.log_position),
                responsible=self._responsible(state),
                latest_run=latest_run,
                pending_request_count=len(pending_requests),
                unread_count=sum(
                    summary.unread_info_message_count for summary in attention.values()
                ),
                first_unread=_first_unread(state, attention),
                latest_unread_excerpt=_latest_unread_excerpt(state, attention),
                failed_run_count=len(failed_runs),
                active_work_item_count=sum(
                    item.phase is WorkPhase.ACTIVE for item in state.work.items
                ),
                result_head_count=len(submissions),
                contextual_preview=contextual_preview,
                next_timer_fire_at=None
                if (instant := next_agent_timer_fire_at(state)) is None
                else OccurredAt(instant),
                waits_only_for_reply=_waits_only_for_reply(state),
                code_execution=_code_execution(state),
                firings_held_until=_firings_held_until(state),
                paused=state.record.paused,
            ),
            state=state,
            pending_requests=pending_requests,
            alerts=self._project_alerts(state),
            deliveries=delivered_messages_for_reader(
                state.communication,
                reader_endpoints(state),
                owner=state.record.context_id,
            ),
            period=period,
            submissions=submissions,
            request_sources=requests,
            failed_runs=failed_runs,
        )

    async def attention(self, call: BoundaryCallContext) -> DashboardAttentionView:
        rows = await self._directory_rows(call)
        pending: list[DashboardContextRequestView] = []
        alerts: list[DashboardContextAlertView] = []
        failed: list[DashboardRunSummaryView] = []
        submissions: list[DashboardContextResultView] = []
        for row in rows:
            state = row.state
            if state is None:
                continue
            pending.extend(row.pending_requests)
            alerts.extend(row.alerts)
            failed.extend(row.failed_runs)
            submissions.extend(row.submissions)
        return DashboardAttentionView(
            observed_at=self._clock(),
            # Oldest first across workspaces; the stable sort keeps one
            # workspace's requests in their recorded order.
            pending_requests=tuple(
                sorted(pending, key=lambda request: request.asked_at)
            ),
            alerts=tuple(alerts),
            failed_runs=tuple(failed),
            submissions=self._with_result_seen(submissions),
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
        """The messages Agents sent the person, across every readable Context.

        Read from the cached per-Context rows the attention read uses; a page
        merges their already sorted deliveries and touches only its own items.
        """

        validate_activity_time_bounds(since, until)
        rows = await self._directory_rows(call)
        sources = tuple(
            DeliverySource(state=row.state, deliveries=row.deliveries)
            for row in rows
            if row.state is not None and row.deliveries is not None
        )
        return delivery_page(
            sources,
            unreadable=sum(1 for row in rows if row.state is None),
            observed_at=self._clock(),
            since=since,
            until=until,
            limit=limit,
            cursor=cursor,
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
        rows = await self._directory_rows(call)
        prices = await to_thread.run_sync(self._read_model_prices)
        return await to_thread.run_sync(
            partial(
                receipt_period,
                tuple(row.period for row in rows if row.period is not None),
                prices,
                self._clock(),
                since=since,
                until=until,
                day_starts=day_starts,
                incomplete=any(
                    row.item.availability is DashboardContextAvailability.UNAVAILABLE
                    or (row.state is not None and row.period is None)
                    for row in rows
                ),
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
        """The latest version of every result, most recently updated first, a page at a time.

        Read from the cached per-Context rows the attention read uses, so a page
        touches only its own items when it marks which versions are unseen.
        """

        rows = await self._directory_rows(call)
        page = await to_thread.run_sync(
            partial(
                read_result_page,
                tuple(
                    ResultSource(
                        item=row.item, heads=row.submissions, reclaimed=row.reclaimed
                    )
                    for row in rows
                    if row.state is not None
                ),
                unreadable=sum(1 for row in rows if row.state is None),
                observed_at=self._clock(),
                query=query,
                context_id=context_id,
                include_archived=include_archived,
                limit=limit,
                cursor=cursor,
            )
        )
        return page.model_copy(update={"items": self._with_result_seen(page.items)})

    async def workspace_applications(
        self, call: BoundaryCallContext
    ) -> DashboardApplicationListView:
        """Personal's and each open workspace's own apps, by their Applications read."""
        rows = await self._directory_rows(call)
        owners = tuple(
            row
            for row in rows
            if row.item.layer in {AgentRole.PERSONAL, AgentRole.WORKSPACE}
            and row.item.lifecycle in {ContextLifecycle.OPEN, None}
        )
        items: list[DashboardContextApplicationView] = []
        for row in owners:
            if row.state is None:
                continue
            items.extend(
                self._with_application_seen(
                    await self._port.applications(call, row.state, owned_only=True)
                )
            )
        return DashboardApplicationListView(
            observed_at=self._clock(),
            items=tuple(items),
            sources=tuple(row.item for row in owners),
        )

    async def progress(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> DashboardContextProgressView:
        state = await self._snapshot(call, context_id)
        requests = await self._port.pending_requests(call, state)
        retry = await to_thread.run_sync(self._provider_retry, state)
        return await to_thread.run_sync(
            self._progress, state, requests, self._clock(), retry
        )

    def _provider_retry(self, state: ContextState) -> DashboardProviderRetryView | None:
        """The model request the live Step waits to send again, if one does.

        The retry loop records each failed attempt with the wait before the
        next; it is current while that Step's decision has not settled.
        """

        live = state.runs[-1] if state.runs else None
        if live is None or live.phase is not RunPhase.RUNNING:
            return None
        step = state.active_step(live.invocation.run_id)
        if step is None:
            return None
        decision = state.operations.decision_of(step.step_id)
        if decision is not None and decision.phase is OperationPhase.SETTLED:
            return None
        record = self._step_diagnostic(
            state.record.context_id, live.invocation.run_id, step.step_id
        )
        if (
            record is None
            or record.code is not RuntimeDiagnosticCode.INFERENCE_RETRY
            or record.attempt is None
            or record.delay_ms is None
        ):
            return None
        return DashboardProviderRetryView(
            attempts=record.attempt,
            next_attempt_at=OccurredAt(record.occurred_at + record.delay_ms / 1000),
        )

    def _progress(
        self,
        state: ContextState,
        requests: tuple[PostedCommunicationMessage, ...],
        now: OccurredAt,
        provider_retry: DashboardProviderRetryView | None = None,
    ) -> DashboardContextProgressView:
        context_id = state.record.context_id
        steps = _work_step_refs(state)
        selected = _progress_run_ids(state)
        return DashboardContextProgressView(
            context_id=context_id,
            cursor=encode_message_log_cursor(state.log_position),
            observed_at=now,
            work_items=tuple(
                self._work_item_view(state, item, steps) for item in state.work.items
            ),
            plan_counts=DashboardContextPlanCountsView(
                total=len(state.work.items),
                completed=sum(
                    item.phase is WorkPhase.COMPLETED for item in state.work.items
                ),
            )
            if state.work.items
            else None,
            pending_requests=self._project_pending_requests(state, requests),
            runs=tuple(
                reversed(
                    [
                        self._run_summary(run, display)
                        for run, display in run_displays(state)
                        if run.invocation.run_id in selected
                    ]
                )
            ),
            attention_run_id=None
            if (attention := run_needing_attention(state)) is None
            else attention.invocation.run_id,
            waits_only_for_reply=_waits_only_for_reply(state),
            code_execution=_code_execution(state),
            continuation_conditions=self._continuation_conditions(state),
            firings_held_until=_firings_held_until(state),
            paused=state.record.paused,
            provider_retry=provider_retry,
        )

    @staticmethod
    def _continuation_conditions(
        state: ContextState,
    ) -> tuple[DashboardContextContinuationView, ...]:
        return tuple(
            DashboardContextContinuationView(
                event_id=record.subscription.subscription_id,
                source_message_id=record.registered_message_id,
                source=record.subscription.source,
                next_fire_at=OccurredAt(instant)
                if (
                    instant := next_fire_at_for_subscription(
                        record.subscription.subscription_id, state.schedules
                    )
                )
                is not None
                else None,
            )
            for record in state.events.subscriptions
            if record.status is EventSubscriptionStatus.ACTIVE
        )

    async def work_item_accounting(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> WorkItemAccounting:
        state = await self._snapshot(call, context_id)
        now = self._clock()
        outcome = state.record.goal_outcome
        end = now if outcome is None else min(now, outcome.occurred_at)
        created_at = await self._created_at(call, state)
        start = min(end, end if created_at is None else created_at)
        prices = await to_thread.run_sync(self._read_model_prices)
        return project_work_item_accounting(
            state,
            start=start,
            end=end,
            resolve_price=prices.by_id.get,
            subscriptions=prices.subscriptions,
        )

    async def summary(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> DashboardContextSummaryView:
        state = await self._snapshot(call, context_id)
        prices = await to_thread.run_sync(self._read_model_prices)
        return await self._read_summary(call, state, prices)

    async def _read_summary(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        prices: ModelPrices,
        period: ReceiptPeriodFacts | None = None,
        *,
        work: ReceiptWorkHistory | None = None,
    ) -> DashboardContextSummaryView:
        now = self._clock()
        created_at = await self._created_at(call, state, kept=work)
        open_ids = frozenset(
            request.message_id for request in await self._pending_requests(call, state)
        )
        originating_requests = await self._originating_requests(call, state)
        return await to_thread.run_sync(
            self._summary,
            state,
            now,
            created_at,
            open_ids,
            originating_requests,
            prices,
            period,
        )

    @staticmethod
    def _summary(
        state: ContextState,
        now: OccurredAt,
        created_at: OccurredAt | None,
        open_ids: frozenset[MessageId],
        originating_requests: tuple[DashboardOriginatingRequestView, ...],
        prices: ModelPrices,
        period: ReceiptPeriodFacts | None,
    ) -> DashboardContextSummaryView:
        context_id = state.record.context_id
        outcome = state.record.goal_outcome
        outcome_at = None if outcome is None else outcome.occurred_at
        ended_at = now if outcome_at is None else min(now, outcome_at)
        asked = tuple(
            message
            for message in state.communication.messages
            if isinstance(message.content, InteractionRequestContent)
        )
        spans: list[tuple[float, float]] = []
        for message in asked:
            response = interaction_response_for(state.communication, message.message_id)
            if response is not None:
                end = response.occurred_at
            elif message.message_id in open_ids:
                end = ended_at
            else:
                continue
            start = message.occurred_at
            if min(end, ended_at) > start:
                spans.append((start, min(end, ended_at)))
        spend = (
            job_spend(
                state,
                context_id,
                resolve_price=prices.by_id.get,
                subscriptions=prices.subscriptions,
            )
            if period is None
            else period.measures.spend(prices, 0.0, float("inf"))
        )
        elapsed = None if created_at is None else max(0.0, ended_at - created_at)
        return DashboardContextSummaryView(
            context_id=context_id,
            cursor=encode_message_log_cursor(state.log_position),
            observed_at=now,
            goal_status=context_goal_status(state),
            created_at=created_at,
            originating_requests=originating_requests,
            outcome_at=outcome_at,
            elapsed_seconds=elapsed,
            waiting_on_person_seconds=_union_length(spans),
            active_seconds=(
                _active_seconds(state, now, elapsed)
                if period is None
                else period.measures.seconds(0.0, float(now))
            ),
            step_count=(
                sum(1 for step in state.steps if step.terminal is not None)
                if period is None
                else period.measures.step_count(0.0, float("inf"))
            ),
            request_count=len(asked),
            open_request_count=len(open_ids),
            input_tokens=spend.usage.input_tokens or 0,
            output_tokens=spend.usage.output_tokens or 0,
            cost_basis=_cost_basis(spend),
            cost=spend.total_cost,
        )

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
        directory = await self._receipt_directory(call, context_id)
        view = directory.view
        seen = self._dashboard_seen()
        result_seen = self._result_seen_versions(seen)
        rows = view.items
        now = self._clock()
        is_ranged = since is not None or until is not None
        start = 0.0 if since is None else since
        end = float("inf") if until is None else until
        if since is not None or until is not None:
            events = directory.event_times
            low = (
                0
                if since is None
                else bisect_left(events, since, key=lambda event: event[0])
            )
            high = (
                len(events)
                if until is None
                else bisect_left(events, until, key=lambda event: event[0])
            )
            ids = dict.fromkeys(owner for _, owner in events[low:high])
            ids.update(
                dict.fromkeys(
                    owner
                    for owner in directory.by_item
                    if directory.period.has_work_activity(owner, start, end, now)
                    or (
                        (measures := self._receipt_measures(directory, owner))
                        is not None
                        and measures.seconds(start, max(start, min(now, end))) > 0
                    )
                )
            )
            if include_open:
                ids.update(dict.fromkeys(directory.open_items))
            rows = tuple(directory.by_item[owner] for owner in ids)
        return view.model_copy(
            update={
                "items": tuple(
                    self._with_receipt_seen(
                        self._receipt_range(
                            row,
                            directory,
                            start,
                            end,
                            now,
                            ranged=is_ranged,
                        ),
                        directory,
                        seen,
                        result_seen,
                    )
                    for row in rows
                ),
                "unattributed": self._unattributed_range(directory, start, end, now)
                if is_ranged
                else view.unattributed,
                "unassigned_results": self._with_result_seen(
                    view.unassigned_results, seen=result_seen
                )
                if since is None and until is None
                else (),
            }
        )

    @staticmethod
    def _unattributed_range(
        directory: _ReceiptDirectory, start: float, end: float, now: float
    ) -> DashboardContextSummaryView:
        """The Context's measures inside the range that no Work item owns."""

        period = directory.period
        active_until = max(start, min(now, end))
        scheduled = max(
            0.0,
            period.measures.seconds(start, active_until)
            - period.step_measures.seconds(start, active_until),
        )
        unowned = None if directory.opening_item is not None else period.unowned
        spend = (
            summarize_spend(())
            if unowned is None
            else unowned.spend(directory.prices, start, end)
        )
        return directory.view.unattributed.model_copy(
            update={
                "active_seconds": scheduled
                + (0.0 if unowned is None else unowned.seconds(start, active_until)),
                "step_count": 0 if unowned is None else unowned.step_count(start, end),
                "input_tokens": spend.usage.input_tokens or 0,
                "output_tokens": spend.usage.output_tokens or 0,
                "cost_basis": _cost_basis(spend),
                "cost": spend.total_cost,
            }
        )

    @staticmethod
    def _receipt_measures(
        directory: _ReceiptDirectory, owner: WorkItemId
    ) -> ReceiptMeasures | None:
        return ContextDashboardQueries._period_work_measures(
            directory.period, owner, directory.opening_item
        )

    @staticmethod
    def _period_work_measures(
        period: ReceiptPeriodFacts, owner: WorkItemId, opening_item: WorkItemId | None
    ) -> ReceiptMeasures | None:
        if owner == opening_item:
            return period.step_measures
        return period.work_measures.get(owner)

    @classmethod
    def _receipt_range(
        cls,
        row: DashboardReceiptRow,
        directory: _ReceiptDirectory,
        start: float,
        end: float,
        now: float,
        *,
        ranged: bool,
    ) -> DashboardReceiptRow:
        if not ranged:
            return row
        measures = cls._receipt_measures(directory, row.work_item_id)
        active_until = max(start, min(now, end))
        active = 0.0 if measures is None else measures.seconds(start, active_until)
        updates: dict[str, object] = {"active_seconds": active}
        spend = (
            summarize_spend(())
            if measures is None
            else measures.spend(directory.prices, start, end)
        )
        updates.update(
            step_count=0 if measures is None else measures.step_count(start, end),
            input_tokens=spend.usage.input_tokens or 0,
            output_tokens=spend.usage.output_tokens or 0,
            cost_basis=_cost_basis(spend),
            cost=spend.total_cost,
        )
        return row.model_copy(
            update={"summary": row.summary.model_copy(update=updates)}
        )

    def _with_receipt_seen(
        self,
        row: DashboardReceiptRow,
        directory: _ReceiptDirectory,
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
                    and directory.result_positions.get(result.result_id, row.version)
                    <= version
                    else result
                    for result in self._with_result_seen(row.results, seen=result_seen)
                ),
                "unseen": version is None or row.version > version,
            }
        )

    async def item_receipt(
        self, call: BoundaryCallContext, context_id: ContextId, item_id: WorkItemId
    ) -> DashboardItemReceipt:
        directory = await self._receipt_directory(call, context_id)
        item = directory.by_item.get(item_id)
        if item is None:
            raise LookupError("Work item has no receipt")
        record, counts, stopped_run = await self._item_receipt_record(
            call, directory, item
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
            activity=record,
            step_counts=counts,
            stopped_run=stopped_run,
            cancellation_note=directory.cancellation_notes.get(item_id),
            compatibility=directory.opening_item == item_id,
        )

    async def _item_receipt_record(
        self,
        call: BoundaryCallContext,
        directory: _ReceiptDirectory,
        item: DashboardReceiptRow,
    ) -> tuple[
        tuple[DashboardWorkActivityItem, ...],
        dict[MessageId, int],
        DashboardRunSummaryView | None,
    ]:
        context_id = item.context_id
        item_id = item.work_item_id
        # Opening one receipt reads its whole activity record: its history.
        state = await self._snapshot(call, context_id)
        scoped_steps = [
            step
            for step in state.steps
            if directory.opening_item == item_id or item_id in step.work_item_ids
        ]
        steps = (
            ReceiptStepIndex.from_steps(state, scoped_steps) if scoped_steps else None
        )
        latest = None if steps is None else steps.latest
        run = None if latest is None else state.run(latest.run_id)
        stopped = (
            run
            if run is not None
            and item.outcome is DashboardReceiptOutcome.NOT_FINISHED
            and run.phase in (RunPhase.FAILED, RunPhase.CANCELLED)
            else None
        )
        stop_id = (
            None if stopped is None or latest is None else latest.terminal_message_id
        )
        ids = directory.messages.get(item_id, ())
        queries = self._receipt_activity_queries()
        activity = await queries.receipt_facts(
            call,
            state,
            ids if stop_id is None else (*ids, stop_id),
            receipt_spawn_subscriptions(state, item_id),
        )
        record, counts = await receipt_step_groups(
            activity,
            steps,
            lambda identity: queries.receipt_fact_position(call, context_id, identity),
        )
        return (
            record,
            counts,
            None
            if stopped is None
            else self._run_summary(stopped, run_display(state, stopped)),
        )

    def _receipt_activity_queries(self) -> ContextActivityQueries:
        if self._receipt_activity is None:
            raise RuntimeError("Receipt queries require the Context activity reader")
        return self._receipt_activity

    async def _receipt_directory(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        snapshot: ContextState | None = None,
    ) -> _ReceiptDirectory:
        async with self._receipt_lock:
            while True:
                state = (
                    await (
                        # Kept receipt totals and the current Steps answer the
                        # rows; without kept totals they come from history.
                        self._snapshot
                        if self._receipt_buckets is None
                        else self._current
                    )(call, context_id)
                    if snapshot is None
                    else snapshot
                )
                prices = await to_thread.run_sync(self._read_model_prices)
                cached = self._receipt_rows.get(context_id)
                if (
                    cached is not None
                    and cached.state is state
                    and cached.prices == prices
                ):
                    return cached
                work = await self._read_receipt_work(call, state)
                if work is not None:
                    period = await self._read_receipt_period(call, state)
                    if period is not None:
                        break
                snapshot = None
            updated = await self._build_receipt_directory(
                call, state, prices, work, period
            )
            if len(self._receipt_rows) >= 64 and context_id not in self._receipt_rows:
                self._receipt_rows.pop(next(iter(self._receipt_rows)))
            self._receipt_rows[context_id] = updated
            return updated

    async def _read_receipt_work(
        self, call: BoundaryCallContext, state: ContextState
    ) -> ReceiptWorkHistory | None:
        if self._receipt_work is not None:
            return await self._receipt_work(call, state)
        if not state.work.items:
            return ReceiptWorkHistory()
        facts = await self._receipt_activity_queries().receipt_work_facts(call, state)
        return ReceiptWorkHistory().with_facts(
            (position, message) for position, _, message in facts
        )

    async def _receipt_fact_positions(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        identities: tuple[MessageId, ...],
    ) -> dict[MessageId, int]:
        if self._receipt_positions is not None:
            return await self._receipt_positions(call, state, identities)
        queries = self._receipt_activity_queries()
        positions = {}
        for identity in identities:
            position = await queries.receipt_fact_position(
                call, state.record.context_id, identity
            )
            if position is not None:
                positions[identity] = int(position)
        return positions

    async def _read_receipt_period(
        self, call: BoundaryCallContext, state: ContextState
    ) -> ReceiptPeriodFacts | None:
        cached = self._rows.get(state.record.context_id)
        if cached is not None and cached.state is state and cached.period is not None:
            return cached.period
        if self._receipt_buckets is None:
            return await to_thread.run_sync(ReceiptPeriodFacts.from_state, state)
        steps = await self._receipt_buckets(call, state)
        return (
            None
            if steps is None
            else await to_thread.run_sync(ReceiptPeriodFacts.from_state, state, steps)
        )

    async def _build_receipt_directory(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        prices: ModelPrices,
        work: ReceiptWorkHistory,
        period: ReceiptPeriodFacts,
    ) -> _ReceiptDirectory:
        base = await self._read_summary(call, state, prices, period, work=work)
        context_id = state.record.context_id
        opening_item = await opening_receipt_item(
            state,
            opening_words=base.originating_requests,
            opened_at=base.created_at,
            goal_revised=work.goal_revised,
        )
        end = min(base.observed_at, base.outcome_at or base.observed_at)
        start = min(end, base.created_at or end)
        observed = float(base.observed_at)
        all_dates = float("inf")
        step_seconds = period.step_measures.seconds(0.0, observed)
        scheduled_seconds = max(0.0, base.active_seconds - step_seconds)

        messages: defaultdict[WorkItemId, list[MessageId]] = defaultdict(list)
        terminal_at: dict[WorkItemId, OccurredAt] = {}
        updated_at: dict[WorkItemId, OccurredAt] = {}
        cancellations: dict[WorkItemId, str] = {}
        created: dict[WorkItemId, OccurredAt] = {}
        events: set[tuple[OccurredAt, WorkItemId]] = set()
        result_owners: defaultdict[MessageId, set[WorkItemId]] = defaultdict(set)
        result_titles: dict[tuple[WorkItemId, MessageId], str] = {}
        for publication in state.results.completions:
            owner = publication.work_item_id
            if owner is None:
                continue
            for ref in publication.refs:
                result_owners[ref.version_id].add(owner)
                if publication.title is not None:
                    result_titles[owner, ref.version_id] = publication.title
        metadata_position = int(work.metadata_position)
        work_positions = {}
        for item in work.items:
            owner = item.item_id
            if item.created_at is not None:
                created[owner] = item.created_at
            if item.terminal_at is not None:
                terminal_at[owner] = item.terminal_at
            if item.updated_at is not None:
                updated_at[owner] = item.updated_at
            if item.cancellation_note is not None:
                cancellations[owner] = item.cancellation_note
            work_positions[owner] = int(item.position)
            events.update((at, owner) for at in item.events)
            messages[owner].extend(item.activity)

        asked = await self._receipt_questions(state, opening_item)
        pending_requests = await self._pending_requests(call, state)
        pending_by_id = {request.message_id: request for request in pending_requests}
        pending = set(pending_by_id)
        latest_communication: dict[WorkItemId, MessageId] = {}
        for owner, questions in asked.items():
            if owner is None:
                continue
            latest = max(
                (
                    fact
                    for question in questions
                    for fact in (
                        question,
                        interaction_response_for(
                            state.communication, question.message_id
                        ),
                    )
                    if fact is not None
                ),
                key=lambda fact: fact.occurred_at,
            )
            latest_communication[owner] = latest.message_id
            for question in questions:
                messages[owner].append(question.message_id)
                response = interaction_response_for(
                    state.communication, question.message_id
                )
                if response is not None:
                    messages[owner].append(response.message_id)

        unread_messages = delivered_messages_for_reader(
            state.communication, reader_endpoints(state), owner=context_id
        ).unread
        unread_by_item: defaultdict[WorkItemId, list[PostedCommunicationMessage]] = (
            defaultdict(list)
        )
        latest_item = max(
            state.work.items,
            key=lambda item: updated_at.get(item.work_item_id, OccurredAt(0)),
            default=None,
        )
        index = communication_index(state.communication)
        for unread in unread_messages:
            message = index.message(unread.message_id)
            if message is None:
                continue
            origin = message.origin
            step = (
                None
                if origin is None or origin.context_id != context_id
                else state.find_step(origin.step_id)
            )
            scope = () if step is None else step.work_item_ids
            owner = opening_item or (
                scope[0]
                if len(scope) == 1
                else None
                if latest_item is None
                else latest_item.work_item_id
            )
            if owner is not None:
                unread_by_item[owner].append(message)

        delivered: defaultdict[WorkItemId, list[DashboardContextResultView]] = (
            defaultdict(list)
        )
        result_list = await self._results.list_snapshot(call, state)
        unassigned: list[DashboardContextResultView] = []
        media_types = {
            record.resource_id: str(record.media_type)
            for record in state.resources.records
        }
        for version in state.results.versions:
            identity = version.ref.version_id
            # Work completion delivers the exact version.
            owners = result_owners[identity]
            if version.work_item_id is not None:
                owners.add(version.work_item_id)
            for owner in owners:
                delivered[owner].append(
                    published_result_view(
                        version,
                        media_types.get(version.file.resource.resource_id),
                        title=result_titles.get((owner, identity), version.title),
                        work_item_id=owner,
                    )
                )
                messages[owner].append(identity)

        for result in result_list.items:
            if result_owners.get(result.result_id):
                continue
            owner = result.work_item_id
            if owner is None:
                unassigned.append(result)
            else:
                delivered[owner].append(result)
                messages[owner].append(result.result_id)

        rows: dict[WorkItemId, DashboardReceiptRow] = {}
        fact_ids: dict[WorkItemId, tuple[MessageId, ...]] = {}
        for item in state.work.items:
            item_id = item.work_item_id
            bounds = period.work_step_bounds.get(item_id)
            if opening_item == item_id and state.current_steps:
                # The Context's first and latest Steps are current state.
                first, latest = state.current_steps[0], state.current_steps[-1]
            elif bounds is None:
                first = latest = None
            else:
                first, latest = state.step(bounds[0]), state.step(bounds[1])
            started = (
                created.get(item_id)
                if first is None
                else state.run(first.run_id).admitted_at or first.started_at
            )
            settled = terminal_at.get(item_id) if item.phase.is_terminal else None
            questions = asked[item_id]
            open_count = sum(message.message_id in pending for message in questions)
            outcome = receipt_outcome(state, item, latest, open_count)
            measures = period.work_measures.get(item_id)
            # An item no Step served has no measured time.
            elapsed = None if measures is None else measures.elapsed(start, end)
            summary = _bucket_summary(
                base,
                elapsed=elapsed,
                active=0.0 if measures is None else measures.seconds(0.0, observed),
                steps=0 if measures is None else measures.step_count(0.0, all_dates),
                spend=None
                if measures is None
                else measures.spend(prices, 0.0, all_dates),
                created=started,
                outcome_at=settled,
                asked=len(questions),
                pending=open_count,
                waiting=_receipt_question_seconds(
                    state, questions, pending, started or start, settled or end
                ),
                goal_status=ContextGoalStatus.RETURNED
                if item.phase is WorkPhase.COMPLETED
                else ContextGoalStatus.PENDING,
            )
            results = tuple(
                sorted(
                    delivered[item_id],
                    key=lambda result: result.committed_at,
                    reverse=True,
                )
            )
            if opening_item == item_id:
                summary = base.model_copy(update={"active_seconds": step_seconds})
                results = tuple(
                    result
                    for result in result_list.items
                    if result.work_item_id == item_id
                )
                if state.record.opened_message_id is not None:
                    messages[item_id].append(state.record.opened_message_id)
            run_id = item.created_by_run_id if latest is None else latest.run_id
            run = None if run_id is None else state.run(run_id)
            version = max(work_positions.get(item_id, 0), metadata_position)
            if summary.created_at is not None and (
                first is not None or opening_item == item_id
            ):
                events.add((summary.created_at, item_id))
            if summary.outcome_at is not None:
                events.add((summary.outcome_at, item_id))
            if (
                run is not None
                and run.phase in (RunPhase.FAILED, RunPhase.CANCELLED)
                and run.settled_at is not None
            ):
                events.add((run.settled_at, item_id))
            events.update((result.committed_at, item_id) for result in results)
            fact_ids[item_id] = tuple(
                identity
                for identity in (
                    latest_communication.get(item_id),
                    None
                    if latest is None
                    else latest.terminal_message_id or latest.started_message_id,
                    None
                    if run is None
                    else run.transition_message_id or run.admitted_message_id,
                    *(result.result_id for result in results),
                )
                if identity is not None
            )
            rows[item_id] = DashboardReceiptRow(
                context_id=context_id,
                work_item_id=item_id,
                version=version,
                goal=item.goal,
                unread_message_count=len(unread_by_item[item_id]),
                latest_unread_excerpt=None
                if not unread_by_item[item_id]
                else _message_start(unread_by_item[item_id][-1]),
                phase=DashboardContextWorkPhase(item.phase.value),
                wait=self._work_wait_view(item),
                updated_at=max(
                    (
                        at
                        for at in (
                            updated_at.get(item_id),
                            None
                            if latest is None
                            else latest.terminal_at or latest.started_at,
                            *(result.committed_at for result in results),
                        )
                        if at is not None
                    ),
                    default=None,
                ),
                latest_run=None
                if run is None
                else self._run_summary(run, run_display(state, run)),
                cancellation_note=cancellations.get(item_id),
                pending_requests=tuple(
                    pending_by_id[message.message_id]
                    for message in questions
                    if message.message_id in pending
                ),
                summary=summary,
                outcome=outcome,
                results=results,
            )

        fact_positions = await self._receipt_fact_positions(
            call,
            state,
            tuple(
                dict.fromkeys(
                    identity
                    for identities in fact_ids.values()
                    for identity in identities
                )
            ),
        )
        rows = {
            item_id: row.model_copy(
                update={
                    "version": max(
                        row.version,
                        *(
                            fact_positions.get(identity, 0)
                            for identity in fact_ids[item_id]
                        ),
                        0,
                    ),
                }
            )
            for item_id, row in rows.items()
        }
        remainder = asked[None]
        unowned = None if opening_item is not None else period.unowned
        # A Step shared by several items counts in each item's row, so the
        # workspace figures come from the Context, never from summed rows.
        unattributed = _bucket_summary(
            base,
            elapsed=0.0
            if unowned is None
            else max(0.0, end - start - period.measures.elapsed(start, end)),
            active=scheduled_seconds
            + (0.0 if unowned is None else unowned.seconds(start, end)),
            steps=0 if unowned is None else unowned.step_count(0.0, all_dates),
            spend=None if unowned is None else unowned.spend(prices, 0.0, all_dates),
            asked=len(remainder),
            pending=sum(message.message_id in pending for message in remainder),
            waiting=_receipt_question_seconds(state, remainder, pending, start, end),
        )
        totals = (
            base
            if opening_item is not None
            else base.model_copy(update={"elapsed_seconds": end - start})
        )
        return _ReceiptDirectory(
            state=state,
            prices=prices,
            period=period,
            opening_item=opening_item,
            by_item=rows,
            messages={item: tuple(records) for item, records in messages.items()},
            cancellation_notes=cancellations,
            event_times=tuple(sorted(events)),
            open_items=tuple(
                item.work_item_id
                for item in state.work.items
                if not item.phase.is_terminal
            ),
            result_positions=fact_positions,
            view=DashboardWorkspaceReceipts(
                context_id=context_id,
                title=context_display_title(state.record),
                totals=totals,
                items=tuple(
                    sorted(
                        rows.values(),
                        key=lambda row: (row.summary.created_at or 0, row.work_item_id),
                    )
                ),
                unattributed=unattributed,
                unassigned_results=tuple(unassigned),
                pending_requests=pending_requests,
                continuation_conditions=self._continuation_conditions(state),
            ),
        )

    async def _originating_requests(
        self, call: BoundaryCallContext, state: ContextState
    ) -> tuple[DashboardOriginatingRequestView, ...]:
        creator = state.record.goal_signature.creator
        if state.record.layer is not AgentRole.WORKSPACE or creator is None:
            return ()
        try:
            personal = await self._port.current(call, creator.context_id)
            if personal.record.layer is not AgentRole.PERSONAL:
                return ()
            if self._read_operation is None:
                personal = await self._snapshot(call, creator.context_id)
                operation = personal.operations.get(creator.operation_id)
            else:
                operation = await self._read_operation(
                    call, creator.context_id, creator.operation_id
                )
        except ContextRuntimeUnavailableError:
            return ()
        if (
            operation is None
            or operation.request.name != ContextHostOperation.OPEN.value
            or operation.run_id != creator.execution_id
        ):
            return ()
        if operation.result is None:
            # The creation is committed before the operation returns the
            # Workspace's eventual goal outcome.
            entry = (await self._port.directory(call)).entry(state.record.context_id)
            if (
                entry is None
                or entry.phase is not ContextProvisioningPhase.READY
                or entry.intent.source_operation_identity
                != (creator.context_id, creator.execution_id, creator.operation_id)
            ):
                return ()

        run = personal.run(creator.execution_id)
        origin = run.invocation.communication_origin
        if origin is None or run.admitted_at is None:
            return ()
        first_step_inputs: tuple[MessageId, ...] = ()
        if run.step_ids:
            step_id = run.step_ids[0]
            first_step = (
                personal.step(step_id)
                if self._read_step is None
                else await self._read_step(call, creator.context_id, step_id)
            )
            first_step_inputs = first_step.inbox_message_ids
        users = {
            binding.endpoint_id
            for binding in personal.communication.endpoint_authority_bindings()
            if binding.authority is MessageAuthority.USER
        }
        requests = (
            DashboardOriginatingRequestView(
                text=message.content.text, sent_at=message.occurred_at
            )
            for message_id in dict.fromkeys((origin.message_id, *first_step_inputs))
            if (message := message_by_id(personal.communication, message_id))
            is not None
            and message.sender_endpoint_id in users
            and message.addressing is MessageAddressing.DIRECTED
            and message.occurred_at <= run.admitted_at
            and isinstance(message.content, TextMessageContent)
        )
        return tuple(sorted(requests, key=lambda request: request.sent_at))

    async def work_item(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        work_item_id: WorkItemId,
    ) -> DashboardContextWorkItemDetailView:
        state = await self._snapshot(call, context_id)
        item = state.work.require(work_item_id)
        if item.context_id != context_id:
            raise LookupError("WorkItem does not belong to this Context")
        return await to_thread.run_sync(self._work_item_detail, state, item)

    def _work_item_detail(
        self, state: ContextState, item: WorkItemRecord
    ) -> DashboardContextWorkItemDetailView:
        plan = self._work_item_view(state, item, _work_step_refs(state))
        evidence = []
        for ref in item.refs:
            posted = message_by_id(state.communication, ref.message_id)
            if (
                posted is not None
                and ref.channel_id is not None
                and ref.channel_id != posted.channel_id
            ):
                raise ValueError("WorkItem evidence names another Message Channel")
            evidence.append(
                DashboardWorkItemRefView(
                    ref=clip_cell(str(ref.message_id), 256),
                    message_id=ref.message_id,
                    channel_id=ref.channel_id if posted is None else posted.channel_id,
                    sender=None
                    if posted is None
                    else endpoint_identity(
                        state, posted.sender_endpoint_id
                    ).display_name,
                    preview=None
                    if posted is None
                    else message_preview_text(
                        posted, communication=state.communication
                    ),
                )
            )
        return DashboardContextWorkItemDetailView(
            **plan.model_dump(mode="python"),
            origin=item.origin.value,
            created_by_run_id=item.created_by_run_id,
            created_from_step_id=item.created_from_step_id,
            cancellation_outcome=None
            if item.cancellation_outcome is None
            else item.cancellation_outcome.value,
            evidence=tuple(evidence),
            activity_steps=work_item_activities(state, item.work_item_id),
        )

    def _work_item_view(
        self,
        state: ContextState,
        item: WorkItemRecord,
        steps: Mapping[WorkItemId, tuple[DashboardStepRef, ...]],
    ) -> DashboardContextWorkItemView:
        context_id = state.record.context_id
        completions = state.results.work_completions(item.work_item_id)
        exact_versions = tuple(
            dict.fromkeys(
                ref.version_id for completion in completions for ref in completion.refs
            )
        )
        return DashboardContextWorkItemView(
            context_id=context_id,
            work_item_id=item.work_item_id,
            goal=item.goal,
            done_when=item.done_when,
            phase=DashboardContextWorkPhase(item.phase.value),
            result_ids=(
                *tuple(head.message_id for head in item.results),
                *exact_versions,
            ),
            result_version=max(
                (ref.version for ref in completions[-1].refs), default=None
            )
            if completions
            else item.results[-1].version
            if item.results
            else None,
            steps=steps.get(item.work_item_id, ()),
            refs=tuple(
                DashboardContextEvidenceRefView(
                    message_id=ref.message_id,
                    channel_id=ref.channel_id,
                )
                for ref in item.refs
            ),
            wait=self._work_wait_view(item),
        )

    @staticmethod
    def _work_wait_view(item: WorkItemRecord) -> DashboardContextWorkWaitView | None:
        if item.active_wait is None:
            return None
        return DashboardContextWorkWaitView.model_validate(
            {
                "run_id": item.active_wait.run_id,
                "registration_id": item.active_wait.registration_id,
                "condition_failure_reported": item.active_wait.condition_failure_reported,
                "wait": item.active_wait.wait.model_dump(mode="json"),
            }
        )

    async def _pending_requests(
        self, call: BoundaryCallContext, state: ContextState
    ) -> tuple[DashboardContextRequestView, ...]:
        requests = await self._port.pending_requests(call, state)
        return await to_thread.run_sync(self._project_pending_requests, state, requests)

    @staticmethod
    def _project_pending_requests(
        state: ContextState, requests: tuple[PostedCommunicationMessage, ...]
    ) -> tuple[DashboardContextRequestView, ...]:
        projected: list[DashboardContextRequestView] = []
        for message in requests:
            if message_by_id(state.communication, message.message_id) != message:
                raise ValueError("Attention request is not canonical in this Context")
            content = message.content
            if not isinstance(content, InteractionRequestContent):
                raise ValueError("Attention request is not an interaction")
            projected.append(
                DashboardContextRequestView(
                    context_id=state.record.context_id,
                    channel_id=message.channel_id,
                    message_id=message.message_id,
                    title=content.request.title,
                    description="\n".join(
                        permission.reason for permission in content.request.permissions
                    )
                    if isinstance(content.request, ApprovalRequest)
                    else content.request.body,
                    permissions=content.request.permissions
                    if isinstance(content.request, ApprovalRequest)
                    else (),
                    asked_at=message.occurred_at,
                )
            )
        return tuple(projected)

    @staticmethod
    def _project_alerts(state: ContextState) -> tuple[DashboardContextAlertView, ...]:
        alerts = tuple(
            DashboardContextAlertView(
                context_id=state.record.context_id,
                channel_id=message.channel_id,
                message_id=message.message_id,
                excerpt=message_preview_text(
                    message, communication=state.communication
                ),
                occurred_at=message.occurred_at,
            )
            for message in unread_alerts_for_reader(
                state.communication, reader_endpoints(state)
            )
        )
        failed: list[DashboardContextAlertView] = []
        for delivery, failed_at in unread_failed_sends(state):
            message = message_by_id(state.communication, delivery.message_id)
            if message is None:
                continue
            failed.append(
                DashboardContextAlertView(
                    context_id=state.record.context_id,
                    channel_id=message.channel_id,
                    message_id=message.message_id,
                    excerpt=message_preview_text(
                        message, communication=state.communication
                    ),
                    occurred_at=failed_at,
                    delivery_failed=True,
                )
            )
        return (*alerts, *failed)

    async def personal(self, call: BoundaryCallContext) -> DashboardPersonalContextView:
        directory = await self._port.directory(call)
        owner = directory.personal_context_id
        if owner is None:
            raise LookupError("Personal Context has not been provisioned")
        state = await self._snapshot(call, owner)
        return DashboardPersonalContextView(
            context_id=owner,
            title=context_display_title(state.record),
            responsible=self._responsible(state),
        )

    async def detail(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> DashboardContextDetailView:
        state = await self._snapshot(call, context_id)
        applications = await self._port.applications(call, state)
        if any(item.context_id != context_id for item in applications):
            raise ValueError("Application projection contains another Context")
        return DashboardContextDetailView(
            context_id=context_id,
            parent_context_id=state.record.parent_context_id,
            layer=state.record.layer,
            title=context_display_title(state.record),
            title_source=state.record.title_source,
            goal=state.record.goal,
            lifecycle=state.record.lifecycle,
            revision=state.record.revision,
            cursor=encode_message_log_cursor(state.log_position),
            observed_at=self._clock(),
            responsible=self._responsible(state),
            application_count=len(applications),
            created_at=await self._created_at(call, state),
            workspace_folder=await self._port.workspace_folder(call, context_id),
            reopens_on_message=state.record.lifecycle is ContextLifecycle.CLOSED
            and await was_reclaimed(
                state,
                lambda owner, command_id: self._port.command_receipt(
                    call, owner, command_id
                ),
            ),
        )

    async def _created_at(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        *,
        kept: ReceiptWorkHistory | None = None,
    ) -> OccurredAt | None:
        opened_id = state.record.opened_message_id
        if opened_id is None:
            return None
        opening = None if kept is None else kept.opening
        if (
            opening is not None
            and opening.message_id == opened_id
            and opening.context_id == state.record.context_id
        ):
            return opening.occurred_at
        message = await self._port.message(call, state.record.context_id, opened_id)
        if (
            message.meta.id != opened_id
            or message.meta.name != CONTEXT_OPENED
            or not isinstance(message.data, ContextOpened)
            or message.data.context_id != state.record.context_id
        ):
            raise ValueError(
                "Context opening reference does not identify its canonical fact"
            )
        return message.meta.at

    async def applications(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        run_id: RunId | None = None,
    ) -> DashboardContextApplicationListView:
        state = await self._snapshot(call, context_id)
        if run_id is not None and not any(
            item.invocation.run_id == run_id for item in state.runs
        ):
            raise LookupError(f"Run does not exist in Context {context_id}: {run_id}")
        items = self._with_application_seen(
            await self._port.applications(call, state, run_id)
        )
        if any(item.context_id != context_id for item in items):
            raise ValueError("Application projection contains another Context")
        if any(item.run_id != run_id for item in items):
            raise ValueError("Application projection contains another Run")
        return DashboardContextApplicationListView(
            context_id=context_id,
            cursor=encode_message_log_cursor(state.log_position),
            observed_at=self._clock(),
            items=items,
        )

    async def runs(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> DashboardRunListView:
        state = await self._snapshot(call, context_id)
        return await to_thread.run_sync(self._runs, state, self._clock())

    def _runs(self, state: ContextState, now: OccurredAt) -> DashboardRunListView:
        return DashboardRunListView(
            context_id=state.record.context_id,
            cursor=encode_message_log_cursor(state.log_position),
            observed_at=now,
            items=tuple(
                reversed(
                    [
                        self._run_summary(run, display)
                        for run, display in run_displays(state)
                    ]
                )
            ),
        )

    async def run(
        self, call: BoundaryCallContext, context_id: ContextId, run_id: RunId
    ) -> DashboardRunDetailView:
        state = await self._snapshot(call, context_id)
        try:
            selected = state.run(run_id)
        except ValueError as error:
            raise LookupError(
                f"Run does not exist in Context {context_id}: {run_id}"
            ) from error
        return await to_thread.run_sync(
            self._run_detail, state, selected, self._clock()
        )

    def _run_detail(
        self, state: ContextState, selected: RunRecord, now: OccurredAt
    ) -> DashboardRunDetailView:
        context_id = state.record.context_id
        run_id = selected.invocation.run_id
        observed = next(
            (
                step_id
                for step_id in reversed(selected.step_ids)
                if state_prompt_namespace(step_id, state) is not None
            ),
            None,
        )
        evidence = selected.step_ids[-1:]
        if observed is not None and observed not in evidence:
            evidence = (observed, *evidence)
        display = run_display(state, selected)
        return DashboardRunDetailView(
            context_id=context_id,
            run_id=run_id,
            cursor=encode_message_log_cursor(state.log_position),
            observed_at=now,
            run=self._run_summary(selected, display),
            configuration=self._configuration(selected),
            naming_usage=self._naming_usage(display.recorded),
            step_count=len(selected.step_ids),
            steps=tuple(
                DashboardStepRef(context_id=context_id, run_id=run_id, step_id=step_id)
                for step_id in evidence
            ),
            observed_namespace_step=None
            if observed is None
            else DashboardStepRef(
                context_id=context_id, run_id=run_id, step_id=observed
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
        parents = {
            entry.intent.context_id: entry.intent.parent_context_id
            for entry in directory.entries
        }
        layers = {
            entry.intent.context_id: entry.intent.layer for entry in directory.entries
        }
        if context_id not in parents:
            await self._snapshot(call, context_id)
            raise LookupError("Context is absent from the canonical directory")
        ancestry: list[ContextId] = []
        current: ContextId | None = context_id
        while current is not None:
            ancestry.append(current)
            current = parents[current]
        ancestry.reverse()
        root = workspace_of((item, layers[item]) for item in ancestry)
        if root is None:
            raise ValueError("Personal Context has no workspace results")
        sources: list[DashboardWorkspaceResultSourceView] = []
        items: list[DashboardContextResultView] = []
        for owner in (root, *directory.descendant_context_ids(root)):
            result = await self._results.list(call, owner)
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

    async def _snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        state = await self._port.snapshot(call, context_id)
        if state.record.context_id != context_id:
            raise ValueError("Navigation read returned another Context")
        return state

    async def _current(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        """Current state, complete while a Step is in flight.

        A Step in flight is measured from its Operations, which are history.
        An executing Context has loaded it already; one a crash interrupted
        loads it here before recovery settles that Step.
        """
        state = await self._port.current(call, context_id)
        if state.record.context_id != context_id:
            raise ValueError("Navigation read returned another Context")
        if not state.has_active_step():
            return state
        return await self._snapshot(call, context_id)

    @staticmethod
    def _configuration(run: RunRecord) -> DashboardRunConfigurationView:
        recorded = run.configuration
        return DashboardRunConfigurationView(
            lineage=recorded.lineage,
            settings=recorded.settings,
            setting_origins=tuple(
                DashboardRunSettingOriginView(
                    name=item.name,
                    scope=item.scope,
                    origin=item.origin,
                )
                for item in recorded.setting_origins
            ),
            plugins=tuple(
                DashboardRunPluginSnapshotView(
                    name=item.name, binding=item.binding, origin=item.origin
                )
                for item in recorded.plugins
            ),
            secrets=tuple(
                DashboardRunSecretSnapshotView(
                    name=item.name,
                    revision=item.binding.revision
                    if item.binding is not None
                    else None,
                    origin=item.origin,
                )
                for item in recorded.secrets
            ),
            permission_scopes=tuple(
                DashboardRunPermissionSnapshotView(
                    origin=item.origin,
                    permissions=item.permissions,
                )
                for item in recorded.permission_scopes
            ),
        )

    @staticmethod
    def _responsible(state: ContextState) -> DashboardResponsibleBindingView | None:
        owner = state.record.responsible_endpoint_id
        if owner is None:
            return None
        descriptor = state.communication.endpoint(owner).endpoint.descriptor
        if not isinstance(descriptor, ContextEndpointDescriptor):
            raise ValueError("Context responsible endpoint has another descriptor kind")
        return DashboardResponsibleBindingView(
            endpoint_id=owner,
            display_name=descriptor.display_name,
            role=descriptor.role,
            driver=descriptor.driver,
        )

    @staticmethod
    def _naming_usage(
        recorded: RunNameRecord | None,
    ) -> DashboardRunNamingUsageView | None:
        if recorded is None or recorded.usage is None or recorded.model_id is None:
            return None
        return DashboardRunNamingUsageView(
            model_id=recorded.model_id,
            input_tokens=recorded.usage.input_tokens,
            cached_input_tokens=recorded.usage.cached_input_tokens,
            output_tokens=recorded.usage.output_tokens,
            total_cost=recorded.usage.total_cost,
        )

    def _run_summary(
        self, run: RunRecord, display: RunDisplay
    ) -> DashboardRunSummaryView:
        if run.admitted_at is None or run.admitted_message_id is None:
            raise ValueError("Run has no canonical admission evidence")
        cause = run_failure_cause(run)
        failure = run.error
        model_failure = dashboard_model_failure(
            None if failure is None else failure.model_failure,
            redact=self._failure_line,
        )
        reason = None
        if failure is not None:
            if cause is DashboardRunFailureCause.AGENT_REPORTED:
                reason = self._redact_failure(failure.agent_sentence)
            elif model_failure is not None:
                kind = model_failure.cause_type or model_failure.code.value
                detail = model_failure.cause or model_failure.upstream
                reason = self._failure_line(f"{kind}: {detail}" if detail else kind)
            else:
                summary = failure.developer.summary
                _, marker, exception = summary.partition("; error_type=")
                kind, separator, detail = exception.partition(" reason=")
                reason = self._failure_line(
                    f"{kind}: {detail}" if marker and separator else summary
                )
        return DashboardRunSummaryView(
            context_id=run.invocation.context_id,
            run_id=run.invocation.run_id,
            name=display.name,
            name_source=None if display.recorded is None else display.recorded.source,
            trigger_excerpt=display.excerpt,
            phase=run.phase,
            admitted_at=run.admitted_at,
            started_at=run.started_at,
            settled_at=run.settled_at,
            failure=reason,
            failure_cause=cause,
            failure_limit=(
                failure.limit
                if failure is not None
                and cause is DashboardRunFailureCause.LIMIT_REACHED
                else None
            ),
            model_failure=model_failure,
        )

    def _failure_line(self, text: str) -> str:
        line = " ".join(self._redact_failure(text).split())
        limit = 320
        return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _firings_held_until(state: ContextState) -> DashboardFiringsHeldUntil | None:
    """What admits the work held firings wait for, when the settled goal holds them.

    Try again answers a failure the runtime recorded; any other settled goal
    reopens with a message.
    """

    if not event_firings_held(state):
        return None
    failed = run_needing_attention(state)
    if (
        failed is not None
        and failed.failure_claim_origin is not RunFailureClaimOrigin.AGENT_CLAIMED
    ):
        return DashboardFiringsHeldUntil.RETRY
    return DashboardFiringsHeldUntil.MESSAGE


def run_failure_cause(run: RunRecord) -> DashboardRunFailureCause | None:
    """Why a failed execution stopped, from its recorded origin and category.

    A failed model request is recorded as the failure's typed model failure,
    so its presence is that cause; a missing origin stays unknown.
    """

    origin = run.failure_claim_origin
    if run.phase is not RunPhase.FAILED or run.error is None or origin is None:
        return None
    if origin is RunFailureClaimOrigin.AGENT_CLAIMED:
        return DashboardRunFailureCause.AGENT_REPORTED
    if origin is RunFailureClaimOrigin.SYSTEM_LIMIT:
        return DashboardRunFailureCause.LIMIT_REACHED
    if run.error.model_failure is not None:
        return DashboardRunFailureCause.MODEL_REQUEST_FAILED
    if run.error.category is ErrorCategory.SANDBOX_FAILED:
        return DashboardRunFailureCause.ENVIRONMENT_FAILED
    if run.error.category is ErrorCategory.WORKSPACE_FOLDER_MISSING:
        return DashboardRunFailureCause.WORKSPACE_FOLDER_MISSING
    return DashboardRunFailureCause.RUNTIME_FAULT
