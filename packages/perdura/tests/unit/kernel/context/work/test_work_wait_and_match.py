"""Behavior of Context-owned WorkItem waits and canonical Message matching.

Every observation goes through the canonical Work command boundary, the Work
and Schedule replay reducers, the durable schedule executor, and the
nearest-deadline schedule service.  No private attribute or manager internal is
inspected.
"""

from __future__ import annotations

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.agent_visible_wait_view import (
    agent_visible_binding,
    agent_visible_views,
    never_shown_binding,
    never_shown_views,
)
from helpers.conversation_state import conversation_of
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.work_item_grounding import grounding_refs
from perdura.abi.execution.done_when import CelCondition
from perdura.abi.execution.driver_spec import DriverKind, LlmDriverSpec
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.handle_ready import ContextGoalIdentity, HandleReady
from perdura.app.schedule_executor import DurableScheduleExecutor
from perdura.infra.runtime.schedule_service import (
    ScheduleAdvanceSignal,
    ScheduleService,
)
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    SCHEDULE_FIRED,
    SCHEDULE_REGISTERED,
    reduce_schedule_message,
)
from perdura.kernel.context.scheduling.models import (
    ScheduleId,
    SchedulePhase,
    ScheduleState,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import (
    decide_cancel,
    decide_create,
    decide_start,
)
from perdura.kernel.context.work.messages import (
    WORK_CANCELLED,
    WORK_WAIT_DEADLINE_NOTICED,
    WORK_WAIT_REGISTERED,
    WORK_WAIT_RESOLVED,
    WORK_WAIT_WITHDRAWN,
    reduce_work_message,
)
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    CreateWorkItem,
    FireWorkDeadline,
    RegisterWorkWait,
    ResolveWorkWait,
    StartWorkItem,
    WorkCancellationReason,
    WorkPhase,
    WorkResolutionMessage,
    WorkState,
    WorkWaitResolutionEntry,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.state import WorkTransitionError
from perdura.kernel.context.work.wait import (
    DeadlineWorkWait,
    MessageMatch,
    MessageWorkWait,
    awaited_handle_wait,
    message_matches,
)
from perdura.kernel.context.work.wait_commands import (
    decide_fire_work_deadline,
    decide_register_work_wait,
    decide_resolve_work_wait,
)
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, ValidationError

_CONTEXT = ContextId("context-residual")
_RUN = RunId("run-residual")
_STEP = StepId("step-residual")
_VALUE_MESSAGE = parse_message_name("residual.value")
_CUSTOM_READY_CONDITION = 'message.meta.name == "custom.ready"'

_SCHEDULE_MESSAGE_NAMES = frozenset(
    {SCHEDULE_REGISTERED, SCHEDULE_CANCELLED, SCHEDULE_FIRED}
)


def _replay_committed(
    message: Message,
    *,
    work: WorkState,
    schedules: ScheduleState,
) -> tuple[WorkState, ScheduleState]:
    """Route one committed Message the way the Job definition registry does.

    A Work decision commits its Work fact, any Schedule fact it settles, and
    the `job.changed` summarising the batch, all at once. `kernel/job/definitions.py`
    registers `job.changed` with the observation-only reducer, so it folds into no
    durable partition; replaying it through a partition reducer here would
    assert a routing rule the Job does not have.
    """

    if message.meta.name == CONTEXT_CHANGED:
        return work, schedules
    if message.meta.name in _SCHEDULE_MESSAGE_NAMES:
        return work, reduce_schedule_message(schedules, message)
    return reduce_work_message(work, message), schedules


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int


def _runtime_message(
    message_id: str,
    *,
    reply_to: str | None = None,
    value: int = 1,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=_VALUE_MESSAGE,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("residual:work"),
            ),
            at=OccurredAt(1.0),
            reply_to=MessageId(reply_to) if reply_to is not None else None,
        ),
        data=_Payload(value=value),
    )


def _endpoint_message(
    message_id: str,
    *,
    endpoint: str,
    reply_to: str,
    value: int = 1,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=_VALUE_MESSAGE,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT,
                endpoint_id=EndpointId(endpoint),
            ),
            at=OccurredAt(1.0),
            reply_to=MessageId(reply_to),
        ),
        data=_Payload(value=value),
    )


def _resolution(message: Message) -> WorkResolutionMessage:
    return WorkResolutionMessage(
        meta=message.meta,
        data=message.data.model_dump(mode="json"),
    )


def _handle_ready(operation_id: str) -> WorkResolutionMessage:
    """The canonical readiness fact one settled Handle operation publishes."""

    return _resolution(
        Message(
            meta=MessageMeta(
                id=MessageId(f"ready:{operation_id}"),
                name=HANDLE_READY,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("residual:handle"),
                ),
                at=OccurredAt(4.0),
            ),
            data=HandleReady(
                operation_id=OperationId(operation_id),
                context_id=_CONTEXT,
                owner_run_id=_RUN,
                identity=ContextGoalIdentity(
                    context_id=ContextId("context-review-r42"),
                ),
                operation="context.run",
                status=OperationOutcome.SUCCEEDED,
            ),
        )
    )


class _WorkJournal:
    """Canonical committed Work and Schedule Messages for one Job."""

    def __init__(self) -> None:
        self.messages: list[Message] = []
        self.positions: dict[MessageId, LogPosition] = {}
        self.work = WorkState()
        self.schedules = ScheduleState()

    def commit(self, batch: tuple[Message, ...]) -> tuple[Message, ...]:
        for message in batch:
            self._apply(message)
            self.messages.append(message)
            self.positions[message.meta.id] = LogPosition(len(self.messages))
        return batch

    @property
    def positioned_work(self) -> WorkState:
        return WorkState(
            items=tuple(
                item
                if item.active_wait is None
                else item.model_copy(
                    update={
                        "active_wait": item.active_wait.model_copy(
                            update={
                                "registration_position": self.positions[
                                    item.active_wait.registration_id
                                ]
                            }
                        )
                    }
                )
                for item in self.work.items
            ),
        )

    def _apply(self, message: Message) -> None:
        self.work, self.schedules = _replay_committed(
            message,
            work=self.work,
            schedules=self.schedules,
        )

    def create_active_item(self, work_item_id: str, *, ordinal: int) -> WorkItemId:
        typed_id = WorkItemId(work_item_id)
        self.commit(
            decide_create(
                CreateWorkItem(
                    work_item_id=typed_id,
                    context_id=_CONTEXT,
                    run_id=_RUN,
                    step_id=_STEP,
                    goal=f"goal-{work_item_id}",
                    initial_refs=grounding_refs(),
                    origin=WorkItemOrigin.AGENT,
                    message_id=MessageId(f"{work_item_id}-created"),
                    occurred_at=OccurredAt(float(ordinal)),
                ),
                self.work,
                self.schedules,
            )
        )
        self.commit(
            decide_start(
                StartWorkItem(
                    work_item_id=typed_id,
                    message_id=MessageId(f"{work_item_id}-started"),
                    occurred_at=OccurredAt(float(ordinal) + 0.1),
                ),
                self.work,
                self.schedules,
            )
        )
        return typed_id

    def register_deadline(
        self,
        work_item_id: WorkItemId,
        *,
        due_at: float,
        suffix: str,
    ) -> MessageId:
        registration_id = MessageId(f"{work_item_id}-wait-{suffix}")
        self.commit(
            decide_register_work_wait(
                RegisterWorkWait(
                    run_id=_RUN,
                    work_item_id=work_item_id,
                    wait=DeadlineWorkWait(due_at=OccurredAt(due_at)),
                    deadline_schedule_id=ScheduleId(
                        f"{work_item_id}-schedule-{suffix}"
                    ),
                    message_id=registration_id,
                    occurred_at=OccurredAt(3.0),
                    schedule_message_id=MessageId(
                        f"{work_item_id}-schedule-registered-{suffix}"
                    ),
                ),
                self.work,
                self.schedules,
            )
        )
        return registration_id

    def register_awaited_handle_wait(
        self,
        work_item_id: WorkItemId,
        *,
        operation_id: OperationId,
        identity: ContextGoalIdentity,
        suffix: str,
    ) -> MessageId:
        registration_id = MessageId(f"{work_item_id}-wait-{suffix}")
        self.commit(
            decide_register_work_wait(
                RegisterWorkWait(
                    run_id=_RUN,
                    work_item_id=work_item_id,
                    wait=awaited_handle_wait(((operation_id, identity),)),
                    message_id=registration_id,
                    occurred_at=OccurredAt(3.0),
                ),
                self.work,
                self.schedules,
            )
        )
        return registration_id

    def register_message_wait(
        self,
        work_item_id: WorkItemId,
        match: MessageMatch,
        *,
        suffix: str,
        deadline_at: float | None = None,
    ) -> MessageId:
        registration_id = MessageId(f"{work_item_id}-wait-{suffix}")
        self.commit(
            decide_register_work_wait(
                RegisterWorkWait(
                    run_id=_RUN,
                    work_item_id=work_item_id,
                    wait=MessageWorkWait(
                        matches=(match,),
                        deadline_at=(
                            OccurredAt(deadline_at) if deadline_at is not None else None
                        ),
                    ),
                    deadline_schedule_id=(
                        ScheduleId(f"{work_item_id}-schedule-{suffix}")
                        if deadline_at is not None
                        else None
                    ),
                    message_id=registration_id,
                    occurred_at=OccurredAt(3.0),
                    schedule_message_id=(
                        MessageId(f"{work_item_id}-schedule-registered-{suffix}")
                        if deadline_at is not None
                        else None
                    ),
                ),
                self.work,
                self.schedules,
            )
        )
        return registration_id


class _ContextScheduleRuntime:
    """Context snapshot and command submission over canonical Work state."""

    def __init__(self, journal: _WorkJournal, *, now: float) -> None:
        self._journal = journal
        self._now = OccurredAt(now)
        self.submitted: list[Command] = []

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        if context_id != _CONTEXT:
            raise AssertionError(f"unexpected context_id={context_id!r}")
        record = ContextRecord(
            context_id=_CONTEXT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Context",
            goal="",
        )
        run = RunRecord(
            permission_goal_epoch=0,
            invocation=RunInvocation(
                context_id=_CONTEXT,
                run_id=_RUN,
                operation_id=OperationId("run-admission"),
            ),
            responsible_endpoint_id=EndpointId("context:residual"),
            driver=LlmDriverSpec(
                kind=DriverKind.LLM,
                model_id="test-model",
                description="Work wait test",
            ),
            configuration=resolve_context(ContextLineage(nodes=(record,))),
            step_ids=(_STEP,),
            attempt=AttemptOrdinal(1),
            phase=RunPhase.RUNNING,
            admitted_message_id=MessageId("run-admitted"),
            admitted_at=OccurredAt(1.0),
            started_at=OccurredAt(1.0),
            system_recovery_ceiling=3,
        )
        step = StepProjection(
            context_id=_CONTEXT,
            run_id=_RUN,
            step_id=_STEP,
            seq=StepSeq(0),
            attempt=AttemptOrdinal(1),
            started_message_id=MessageId("step-started"),
            started_at=OccurredAt(1.0),
            inbox_message_ids=(),
        )
        return ContextState(
            record=record,
            runs=(run,),
            steps=(step,),
            conversation=conversation_of((step,)),
            work=self._journal.positioned_work,
            schedules=self._journal.schedules,
        )

    def command_time(self) -> OccurredAt:
        return self._now

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        del deadline
        if context_id != _CONTEXT:
            raise AssertionError(f"unexpected context_id={context_id!r}")
        self.submitted.append(command)
        batch = self._journal.commit(
            decide_fire_work_deadline(
                FireWorkDeadline.model_validate(command.data),
                self._journal.work,
                self._journal.schedules,
            )
        )
        return AppendReceipt(
            first_position=LogPosition(len(self._journal.messages) - len(batch) + 1),
            last_position=LogPosition(len(self._journal.messages)),
            message_ids=tuple(message.meta.id for message in batch),
        )


class _UnusedDeliveryCatchUp:
    async def catch_up(self, context_id: ContextId) -> None:
        raise AssertionError(
            f"delivery catch-up is not part of Work waits; {context_id!r}"
        )


class _RecordingClock:
    def __init__(self) -> None:
        self.waits: list[OccurredAt] = []
        self._events: dict[OccurredAt, anyio.Event] = {}
        self._waited = anyio.Event()

    async def wait_until(self, due_at: OccurredAt) -> None:
        self.waits.append(due_at)
        waited, self._waited = self._waited, anyio.Event()
        waited.set()
        await self._events.setdefault(due_at, anyio.Event()).wait()

    async def wait_for_count(self, expected: int) -> None:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while len(self.waits) < expected:
                await self._waited.wait()


# --- RESIDUAL-WORK-WAIT-001 ------------------------------------------------


async def test_earliest_pending_due_time_is_the_only_schedule_obligation() -> None:
    journal = _WorkJournal()
    late = journal.create_active_item("work-late", ordinal=1)
    early = journal.create_active_item("work-early", ordinal=2)
    journal.register_deadline(late, due_at=90.0, suffix="a")
    journal.register_deadline(early, due_at=30.0, suffix="a")
    runtime = _ContextScheduleRuntime(journal, now=1.0)
    executor = DurableScheduleExecutor(
        runtime=runtime,
        deliveries=_UnusedDeliveryCatchUp(),
    )

    nearest = await executor.reconcile(_CONTEXT)

    assert nearest == OccurredAt(30.0)
    assert runtime.submitted == []

    message_only = _WorkJournal()
    waiting = message_only.create_active_item("work-message", ordinal=1)
    message_only.register_message_wait(
        waiting,
        MessageMatch(reply_to=MessageId("question")),
        suffix="a",
    )
    message_runtime = _ContextScheduleRuntime(message_only, now=1.0)

    assert message_only.schedules.schedules == ()
    assert (
        await DurableScheduleExecutor(
            runtime=message_runtime,
            deliveries=_UnusedDeliveryCatchUp(),
        ).reconcile(_CONTEXT)
        is None
    )


async def test_deadline_and_message_resolution_commit_distinct_canonical_facts() -> (
    None
):
    deadline_journal = _WorkJournal()
    deadline_item = deadline_journal.create_active_item("work-deadline", ordinal=1)
    deadline_registration = deadline_journal.register_deadline(
        deadline_item, due_at=30.0, suffix="a"
    )
    fired = deadline_journal.commit(
        decide_fire_work_deadline(
            FireWorkDeadline(
                work_item_id=deadline_item,
                registration_id=deadline_registration,
                schedule_id=ScheduleId("work-deadline-schedule-a"),
                schedule_message_id=MessageId("deadline-schedule-fired"),
                work_message_id=MessageId("deadline-wait-resolved"),
                fired_at=OccurredAt(30.0),
            ),
            deadline_journal.work,
            deadline_journal.schedules,
        )
    )

    message_journal = _WorkJournal()
    message_item = message_journal.create_active_item("work-message", ordinal=1)
    message_registration = message_journal.register_message_wait(
        message_item,
        MessageMatch(reply_to=MessageId("question")),
        suffix="a",
    )
    answer = _runtime_message("answer", reply_to="question")
    resolved = message_journal.commit(
        decide_resolve_work_wait(
            ResolveWorkWait(
                work_item_id=message_item,
                registration_id=message_registration,
                resolutions=(
                    WorkWaitResolutionEntry(
                        resolution_id=answer.meta.id,
                        resolution_message=_resolution(answer),
                        resolution_position=LogPosition(2),
                    ),
                ),
                registration_position=LogPosition(1),
                message_id=MessageId("message-wait-resolved"),
                occurred_at=OccurredAt(4.0),
            ),
            message_journal.work,
            message_journal.schedules,
            views=agent_visible_views,
        )
    )

    # Each batch also carries the one `job.changed` summarising the visible
    # Work transition it commits, in the same atomic batch.
    assert tuple(message.meta.name for message in fired) == (
        SCHEDULE_FIRED,
        WORK_WAIT_RESOLVED,
        CONTEXT_CHANGED,
    )
    assert tuple(message.meta.name for message in resolved) == (
        WORK_WAIT_RESOLVED,
        CONTEXT_CHANGED,
    )
    deadline_fact = fired[1].data
    message_fact = resolved[0].data
    assert (deadline_fact.work_item_id, deadline_fact.registration_id) == (
        deadline_item,
        deadline_registration,
    )
    assert deadline_fact.resolution_ids == (MessageId("deadline-schedule-fired"),)
    assert (message_fact.work_item_id, message_fact.registration_id) == (
        message_item,
        message_registration,
    )
    assert message_fact.resolution_ids == (answer.meta.id,)
    assert deadline_fact != message_fact


async def test_matching_message_resolves_once_and_a_non_match_changes_nothing() -> None:
    journal = _WorkJournal()
    item = journal.create_active_item("work-once", ordinal=1)
    registration = journal.register_message_wait(
        item,
        MessageMatch(reply_to=MessageId("question")),
        suffix="a",
    )
    unrelated = _runtime_message("unrelated", reply_to="other-question")
    before = journal.work

    with pytest.raises(WorkTransitionError, match="does not satisfy"):
        decide_resolve_work_wait(
            ResolveWorkWait(
                work_item_id=item,
                registration_id=registration,
                resolutions=(
                    WorkWaitResolutionEntry(
                        resolution_id=unrelated.meta.id,
                        resolution_message=_resolution(unrelated),
                        resolution_position=LogPosition(2),
                    ),
                ),
                registration_position=LogPosition(1),
                message_id=MessageId("rejected-resolution"),
                occurred_at=OccurredAt(4.0),
            ),
            journal.work,
            journal.schedules,
            views=agent_visible_views,
        )
    assert journal.work == before

    answer = _runtime_message("answer", reply_to="question")
    journal.commit(
        decide_resolve_work_wait(
            ResolveWorkWait(
                work_item_id=item,
                registration_id=registration,
                resolutions=(
                    WorkWaitResolutionEntry(
                        resolution_id=answer.meta.id,
                        resolution_message=_resolution(answer),
                        resolution_position=LogPosition(2),
                    ),
                ),
                registration_position=LogPosition(1),
                message_id=MessageId("accepted-resolution"),
                occurred_at=OccurredAt(5.0),
            ),
            journal.work,
            journal.schedules,
            views=agent_visible_views,
        )
    )
    record = journal.work.require(item)

    assert record.phase is WorkPhase.ACTIVE
    assert record.active_wait is None
    resolutions = [
        message
        for message in journal.messages
        if message.meta.name == WORK_WAIT_RESOLVED
    ]
    assert [message.meta.id for message in resolutions] == [
        MessageId("accepted-resolution")
    ]
    # The canonical resolution -- not the `job.changed` summarising the same
    # batch -- is what names the matched answer as its cause.
    assert resolutions[-1].meta.caused_by == answer.meta.id

    with pytest.raises(WorkTransitionError, match="registration does not exist"):
        decide_resolve_work_wait(
            ResolveWorkWait(
                work_item_id=item,
                registration_id=registration,
                resolutions=(
                    WorkWaitResolutionEntry(
                        resolution_id=answer.meta.id,
                        resolution_message=_resolution(answer),
                        resolution_position=LogPosition(2),
                    ),
                ),
                registration_position=LogPosition(1),
                message_id=MessageId("second-resolution"),
                occurred_at=OccurredAt(6.0),
            ),
            journal.work,
            journal.schedules,
            views=agent_visible_views,
        )


async def test_revocation_cancels_the_obligation_and_prevents_later_resolution() -> (
    None
):
    journal = _WorkJournal()
    item = journal.create_active_item("work-revoked", ordinal=1)
    registration = journal.register_deadline(item, due_at=30.0, suffix="a")
    schedule_id = ScheduleId("work-revoked-schedule-a")

    batch = journal.commit(
        decide_cancel(
            CancelWorkItem(
                work_item_id=item,
                reason=WorkCancellationReason.REQUESTED,
                message_id=MessageId("work-revoked-cancelled"),
                occurred_at=OccurredAt(4.0),
                deadline_cancel_message_id=MessageId("work-revoked-schedule-cancelled"),
            ),
            journal.work,
            journal.schedules,
        )
    )

    assert tuple(message.meta.name for message in batch) == (
        WORK_CANCELLED,
        SCHEDULE_CANCELLED,
        CONTEXT_CHANGED,
    )
    assert journal.schedules.require(schedule_id).phase is SchedulePhase.CANCELLED
    assert journal.work.require(item).active_wait is None

    runtime = _ContextScheduleRuntime(journal, now=90.0)

    assert (
        await DurableScheduleExecutor(
            runtime=runtime,
            deliveries=_UnusedDeliveryCatchUp(),
        ).reconcile(_CONTEXT)
        is None
    )
    with pytest.raises(WorkTransitionError, match="registration does not exist"):
        decide_fire_work_deadline(
            FireWorkDeadline(
                work_item_id=item,
                registration_id=registration,
                schedule_id=schedule_id,
                schedule_message_id=MessageId("late-schedule-fired"),
                work_message_id=MessageId("late-wait-resolved"),
                fired_at=OccurredAt(90.0),
            ),
            journal.work,
            journal.schedules,
        )


async def test_restart_rebuilds_pending_waits_and_fires_each_deadline_once() -> None:
    journal = _WorkJournal()
    item = journal.create_active_item("work-restart", ordinal=1)
    registration = journal.register_deadline(item, due_at=30.0, suffix="a")

    replayed_work = WorkState()
    replayed_schedules = ScheduleState()
    for message in journal.messages:
        replayed_work, replayed_schedules = _replay_committed(
            message,
            work=replayed_work,
            schedules=replayed_schedules,
        )

    assert replayed_work == journal.work
    assert replayed_schedules == journal.schedules
    rebuilt = replayed_work.require(item).active_wait
    assert rebuilt is not None
    assert rebuilt.registration_id == registration
    assert rebuilt.wait == DeadlineWorkWait(due_at=OccurredAt(30.0))

    runtime = _ContextScheduleRuntime(journal, now=31.0)
    executor = DurableScheduleExecutor(
        runtime=runtime,
        deliveries=_UnusedDeliveryCatchUp(),
    )

    assert await executor.reconcile(_CONTEXT) is None
    assert await executor.reconcile(_CONTEXT) is None
    assert len(runtime.submitted) == 1
    assert [
        message.meta.name
        for message in journal.messages
        if message.meta.name in {SCHEDULE_FIRED, WORK_WAIT_RESOLVED}
    ] == [SCHEDULE_FIRED, WORK_WAIT_RESOLVED]
    assert journal.work.require(item).phase is WorkPhase.ACTIVE


def test_restart_rebuilds_the_awaited_handle_identity_from_the_message_log() -> None:
    """A restarted Context still knows which Handle a pending wait names."""

    journal = _WorkJournal()
    item = journal.create_active_item("work-awaited", ordinal=1)
    registration = journal.register_awaited_handle_wait(
        item,
        operation_id=OperationId("operation-review"),
        identity=ContextGoalIdentity(context_id=ContextId("context-review-r42")),
        suffix="a",
    )
    free_item = journal.create_active_item("work-free", ordinal=2)
    journal.register_message_wait(
        free_item,
        MessageMatch(cel_condition=CelCondition(expression=_CUSTOM_READY_CONDITION)),
        suffix="a",
    )

    replayed = WorkState()
    replayed_schedules = ScheduleState()
    for message in journal.messages:
        replayed, replayed_schedules = _replay_committed(
            message,
            work=replayed,
            schedules=replayed_schedules,
        )

    rebuilt = replayed.require(item).active_wait
    assert rebuilt is not None
    assert rebuilt.registration_id == registration
    # The identity survives replay on the match it belongs to, so a restarted
    # Context knows which Handle the wait names without re-deriving it from the
    # matching expression; a wait names every Handle it started.
    assert rebuilt.wait == awaited_handle_wait(
        (
            (
                OperationId("operation-review"),
                ContextGoalIdentity(context_id=ContextId("context-review-r42")),
            ),
        )
    )
    free_wait = replayed.require(free_item).active_wait
    assert free_wait is not None
    assert all(match.awaited_identity is None for match in free_wait.wait.matches)


def test_an_awaited_handle_wait_resolves_only_on_that_operations_readiness() -> None:
    """Two Runs can share one awaited identity kind; the Operation separates them."""

    wait = awaited_handle_wait(((OperationId("operation-review"), None),))

    assert message_matches(
        wait.matches[0], _handle_ready("operation-review"), view=agent_visible_binding
    )
    assert not message_matches(
        wait.matches[0], _handle_ready("operation-other"), view=agent_visible_binding
    )


@pytest.mark.anyio
async def test_newly_committed_earlier_deadline_wakes_the_schedule_observer() -> None:
    journal = _WorkJournal()
    far = journal.create_active_item("work-far", ordinal=1)
    journal.register_deadline(far, due_at=900.0, suffix="a")
    runtime = _ContextScheduleRuntime(journal, now=1.0)
    signal = ScheduleAdvanceSignal()
    clock = _RecordingClock()
    service = ScheduleService(
        context_id=_CONTEXT,
        signal=signal,
        reconciler=DurableScheduleExecutor(
            runtime=runtime,
            deliveries=_UnusedDeliveryCatchUp(),
        ),
        clock=clock,
    )

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(service.run)
        await clock.wait_for_count(1)
        near = journal.create_active_item("work-near", ordinal=2)
        journal.register_deadline(near, due_at=5.0, suffix="a")
        signal.publish(LogPosition(len(journal.messages)))
        await clock.wait_for_count(2)
        await signal.aclose()

    assert clock.waits == [OccurredAt(900.0), OccurredAt(5.0)]
    assert runtime.submitted == []


# --- RESIDUAL-WORK-MATCH-001 -----------------------------------------------


def test_message_match_requires_every_declared_constraint_on_one_message() -> None:
    match = MessageMatch(
        reply_to=MessageId("question"),
        cel_condition=CelCondition(
            expression=(
                f'message.meta.name == "{_VALUE_MESSAGE}" && '
                'message.meta.source.kind == "endpoint" && '
                'message.meta.source.endpoint_id == "context:source"'
            )
        ),
    )
    satisfying = _endpoint_message(
        "answer",
        endpoint="context:source",
        reply_to="question",
        value=4,
    )

    assert message_matches(match, satisfying, view=agent_visible_binding) is True


def test_message_match_difference_in_one_constraint_rejects_without_state_change() -> (
    None
):
    match = MessageMatch(
        reply_to=MessageId("question"),
        cel_condition=CelCondition(
            expression=(
                f'message.meta.name == "{_VALUE_MESSAGE}" && '
                'message.meta.source.kind == "endpoint" && '
                'message.meta.source.endpoint_id == "context:source"'
            )
        ),
    )
    journal = _WorkJournal()
    item = journal.create_active_item("work-strict", ordinal=1)
    registration = journal.register_message_wait(item, match, suffix="a")
    before_work = journal.work
    before_messages = tuple(journal.messages)
    rejected = (
        _endpoint_message(
            "wrong-parent", endpoint="context:source", reply_to="other", value=4
        ),
        _endpoint_message(
            "wrong-endpoint", endpoint="task:other", reply_to="question", value=4
        ),
        _runtime_message("wrong-source", reply_to="question"),
    )

    for message in rejected:
        assert message_matches(match, message, view=agent_visible_binding) is False
        with pytest.raises(WorkTransitionError, match="does not satisfy"):
            decide_resolve_work_wait(
                ResolveWorkWait(
                    work_item_id=item,
                    registration_id=registration,
                    resolutions=(
                        WorkWaitResolutionEntry(
                            resolution_id=message.meta.id,
                            resolution_message=_resolution(message),
                            resolution_position=LogPosition(2),
                        ),
                    ),
                    registration_position=LogPosition(1),
                    message_id=MessageId(f"rejected-{message.meta.id}"),
                    occurred_at=OccurredAt(4.0),
                ),
                journal.work,
                journal.schedules,
                views=agent_visible_views,
            )

    assert journal.work == before_work
    assert tuple(journal.messages) == before_messages


def test_a_message_the_task_was_not_shown_resolves_no_conditioned_wait() -> None:
    """WAIT-VIEW-003 at the Work command boundary: a candidate with no

    Agent-visible view satisfies no `cel_condition`, so the resolution the
    executor could have claimed for it is refused and the Work state is
    unchanged. A wait with only `reply_to` reads no view and is untouched.
    """

    match = MessageMatch(
        cel_condition=CelCondition(
            expression=f'message.meta.name == "{_VALUE_MESSAGE}"'
        )
    )
    journal = _WorkJournal()
    item = journal.create_active_item("work-unshown", ordinal=1)
    registration = journal.register_message_wait(item, match, suffix="a")
    before_work = journal.work
    before_messages = tuple(journal.messages)
    candidate = _runtime_message("unshown-answer")

    assert message_matches(match, candidate, view=agent_visible_binding) is True
    assert message_matches(match, candidate, view=never_shown_binding) is False

    with pytest.raises(WorkTransitionError, match="does not satisfy"):
        decide_resolve_work_wait(
            ResolveWorkWait(
                work_item_id=item,
                registration_id=registration,
                resolutions=(
                    WorkWaitResolutionEntry(
                        resolution_id=candidate.meta.id,
                        resolution_message=_resolution(candidate),
                        resolution_position=LogPosition(2),
                    ),
                ),
                registration_position=LogPosition(1),
                message_id=MessageId("unshown-resolution"),
                occurred_at=OccurredAt(4.0),
            ),
            journal.work,
            journal.schedules,
            views=never_shown_views,
        )

    assert journal.work == before_work
    assert tuple(journal.messages) == before_messages
    assert (
        message_matches(
            MessageMatch(reply_to=MessageId("question")),
            _runtime_message("reply", reply_to="question"),
            view=never_shown_binding,
        )
        is True
    )


def test_message_match_without_any_declared_constraint_matches_any_message() -> None:
    match = MessageMatch()

    assert (
        message_matches(match, _runtime_message("first"), view=agent_visible_binding)
        is True
    )
    assert (
        message_matches(
            match,
            _endpoint_message(
                "second",
                endpoint="context:source",
                reply_to="question",
                value=4,
            ),
            view=agent_visible_binding,
        )
        is True
    )
    assert MessageWorkWait(matches=(match,)).matches == (match,)


def test_message_matching_is_deterministic_and_free_of_side_effects() -> None:
    match = MessageMatch(reply_to=MessageId("question"))
    journal = _WorkJournal()
    item = journal.create_active_item("work-pure", ordinal=1)
    journal.register_message_wait(item, match, suffix="a")
    before_work = journal.work
    before_messages = tuple(journal.messages)
    candidate = _runtime_message("answer", reply_to="question", value=5)

    outcomes = {
        message_matches(match, candidate, view=agent_visible_binding) for _ in range(5)
    }

    assert outcomes == {True}
    assert journal.work == before_work
    assert tuple(journal.messages) == before_messages
    assert match == MessageMatch(reply_to=MessageId("question"))


def test_message_match_has_one_full_message_condition_and_no_alias_fields() -> None:
    # `awaited_identity` is descriptive, not a constraint: it records which
    # Handle this match names and matching never reads it, which is
    # why it is not one of the alias fields this test forbids.
    assert set(MessageMatch.model_fields) == {
        "reply_to",
        "cel_condition",
        "awaited_identity",
    }
    for rejected_field in (
        "source_endpoint",
        "name",
        "where",
        "expression",
        "any_of",
        "all_of",
        "not_",
        "predicate",
    ):
        with pytest.raises(ValidationError, match=r"extra_forbidden|Extra inputs"):
            MessageMatch.model_validate(
                {"reply_to": "question", rejected_field: "anything"}
            )


async def test_or_semantics_come_from_multiple_registered_message_waits() -> None:
    journal = _WorkJournal()
    first = journal.create_active_item("work-alternative-a", ordinal=1)
    second = journal.create_active_item("work-alternative-b", ordinal=2)
    first_registration = journal.register_message_wait(
        first,
        MessageMatch(reply_to=MessageId("question-a")),
        suffix="a",
    )
    second_registration = journal.register_message_wait(
        second,
        MessageMatch(reply_to=MessageId("question-b")),
        suffix="a",
    )
    answer_b = _runtime_message("answer-b", reply_to="question-b")

    journal.commit(
        decide_resolve_work_wait(
            ResolveWorkWait(
                work_item_id=second,
                registration_id=second_registration,
                resolutions=(
                    WorkWaitResolutionEntry(
                        resolution_id=answer_b.meta.id,
                        resolution_message=_resolution(answer_b),
                        resolution_position=LogPosition(2),
                    ),
                ),
                registration_position=LogPosition(1),
                message_id=MessageId("alternative-b-resolved"),
                occurred_at=OccurredAt(5.0),
            ),
            journal.work,
            journal.schedules,
            views=agent_visible_views,
        )
    )

    assert journal.work.require(second).active_wait is None
    still_waiting = journal.work.require(first).active_wait
    assert still_waiting is not None
    assert still_waiting.registration_id == first_registration
    assert journal.work.require(first).phase is WorkPhase.ACTIVE
    assert [
        message.meta.name
        for message in journal.messages
        if message.meta.name == WORK_WAIT_REGISTERED
    ] == [WORK_WAIT_REGISTERED, WORK_WAIT_REGISTERED]


# --- RESIDUAL-WORK-WAIT-DEADLINE-NOTICE-001 --------------------------------
# A bounded wait does not touch what it waits for.


async def test_a_deadline_wakes_without_resolving() -> None:
    journal = _WorkJournal()
    item = journal.create_active_item("work-notice", ordinal=1)
    registration = journal.register_message_wait(
        item,
        MessageMatch(reply_to=MessageId("question")),
        suffix="a",
        deadline_at=30.0,
    )
    before_wait = journal.work.require(item).active_wait
    schedule_id = ScheduleId("work-notice-schedule-a")

    fired = journal.commit(
        decide_fire_work_deadline(
            FireWorkDeadline(
                work_item_id=item,
                registration_id=registration,
                schedule_id=schedule_id,
                schedule_message_id=MessageId("notice-schedule-fired"),
                work_message_id=MessageId("notice-fired"),
                fired_at=OccurredAt(30.0),
            ),
            journal.work,
            journal.schedules,
        )
    )

    assert tuple(message.meta.name for message in fired) == (
        SCHEDULE_FIRED,
        WORK_WAIT_DEADLINE_NOTICED,
        CONTEXT_CHANGED,
    )
    notice = fired[1].data
    assert (notice.work_item_id, notice.registration_id) == (item, registration)
    record = journal.work.require(item)
    # The Run wakes with a notice, but the wait itself -- same registration,
    # same match, untouched -- is exactly as it was: no resolution occurred.
    assert record.phase is WorkPhase.ACTIVE
    assert record.active_wait == before_wait
    assert journal.schedules.require(schedule_id).phase is SchedulePhase.FIRED


async def test_a_late_message_still_resolves_after_timeout() -> None:
    journal = _WorkJournal()
    item = journal.create_active_item("work-late-resolve", ordinal=1)
    registration = journal.register_message_wait(
        item,
        MessageMatch(reply_to=MessageId("question")),
        suffix="a",
        deadline_at=30.0,
    )
    journal.commit(
        decide_fire_work_deadline(
            FireWorkDeadline(
                work_item_id=item,
                registration_id=registration,
                schedule_id=ScheduleId("work-late-resolve-schedule-a"),
                schedule_message_id=MessageId("late-schedule-fired"),
                work_message_id=MessageId("late-notice-fired"),
                fired_at=OccurredAt(30.0),
            ),
            journal.work,
            journal.schedules,
        )
    )
    assert journal.work.require(item).phase is WorkPhase.ACTIVE

    answer = _runtime_message("late-answer", reply_to="question")
    resolved = journal.commit(
        decide_resolve_work_wait(
            ResolveWorkWait(
                work_item_id=item,
                registration_id=registration,
                resolutions=(
                    WorkWaitResolutionEntry(
                        resolution_id=answer.meta.id,
                        resolution_message=_resolution(answer),
                        resolution_position=LogPosition(2),
                    ),
                ),
                registration_position=LogPosition(1),
                message_id=MessageId("late-wait-resolved"),
                occurred_at=OccurredAt(40.0),
            ),
            journal.work,
            journal.schedules,
            views=agent_visible_views,
        )
    )

    # The already-fired deadline raises nothing here and the wait resolves
    # normally against the late-arriving Message -- exactly one terminal
    # resolution, and the timeout notice committed earlier is never counted
    # as one.
    assert tuple(message.meta.name for message in resolved) == (
        WORK_WAIT_RESOLVED,
        CONTEXT_CHANGED,
    )
    record = journal.work.require(item)
    assert record.phase is WorkPhase.ACTIVE
    assert record.active_wait is None
    resolutions = [
        message
        for message in journal.messages
        if message.meta.name == WORK_WAIT_RESOLVED
    ]
    assert len(resolutions) == 1
    assert resolutions[0].data.resolution_ids == (answer.meta.id,)


async def test_a_fast_message_suppresses_the_timeout() -> None:
    journal = _WorkJournal()
    item = journal.create_active_item("work-fast", ordinal=1)
    registration = journal.register_message_wait(
        item,
        MessageMatch(reply_to=MessageId("question")),
        suffix="a",
        deadline_at=30.0,
    )
    schedule_id = ScheduleId("work-fast-schedule-a")
    assert journal.schedules.require(schedule_id).phase is SchedulePhase.PENDING

    answer = _runtime_message("fast-answer", reply_to="question")
    resolved = journal.commit(
        decide_resolve_work_wait(
            ResolveWorkWait(
                work_item_id=item,
                registration_id=registration,
                resolutions=(
                    WorkWaitResolutionEntry(
                        resolution_id=answer.meta.id,
                        resolution_message=_resolution(answer),
                        resolution_position=LogPosition(2),
                    ),
                ),
                registration_position=LogPosition(1),
                message_id=MessageId("fast-wait-resolved"),
                occurred_at=OccurredAt(5.0),
                deadline_cancel_message_id=MessageId("fast-schedule-cancelled"),
            ),
            journal.work,
            journal.schedules,
            views=agent_visible_views,
        )
    )

    assert tuple(message.meta.name for message in resolved) == (
        WORK_WAIT_RESOLVED,
        SCHEDULE_CANCELLED,
        CONTEXT_CHANGED,
    )
    assert journal.schedules.require(schedule_id).phase is SchedulePhase.CANCELLED
    assert journal.work.require(item).active_wait is None

    # The cancelled schedule can never fire afterwards, so no timeout notice
    # is ever delivered for this wait.
    runtime = _ContextScheduleRuntime(journal, now=90.0)
    assert (
        await DurableScheduleExecutor(
            runtime=runtime,
            deliveries=_UnusedDeliveryCatchUp(),
        ).reconcile(_CONTEXT)
        is None
    )
    assert not any(
        message.meta.name == WORK_WAIT_DEADLINE_NOTICED for message in journal.messages
    )


async def test_omitting_timeout_is_unchanged() -> None:
    journal = _WorkJournal()
    item = journal.create_active_item("work-no-timeout", ordinal=1)
    registration = journal.register_message_wait(
        item,
        MessageMatch(reply_to=MessageId("question")),
        suffix="a",
    )

    # No deadline_at means no schedule at all -- the pre-existing code path.
    assert journal.schedules.schedules == ()
    assert journal.work.require(item).active_wait.wait == MessageWorkWait(
        matches=(MessageMatch(reply_to=MessageId("question")),)
    )

    answer = _runtime_message("no-timeout-answer", reply_to="question")
    resolved = journal.commit(
        decide_resolve_work_wait(
            ResolveWorkWait(
                work_item_id=item,
                registration_id=registration,
                resolutions=(
                    WorkWaitResolutionEntry(
                        resolution_id=answer.meta.id,
                        resolution_message=_resolution(answer),
                        resolution_position=LogPosition(2),
                    ),
                ),
                registration_position=LogPosition(1),
                message_id=MessageId("no-timeout-resolved"),
                occurred_at=OccurredAt(5.0),
            ),
            journal.work,
            journal.schedules,
            views=agent_visible_views,
        )
    )

    assert tuple(message.meta.name for message in resolved) == (
        WORK_WAIT_RESOLVED,
        CONTEXT_CHANGED,
    )
    assert journal.work.require(item).active_wait is None


# --- WAIT-REPLACE-001/004 --------------------------------------------------
# A new wait replaces the held one.


def test_one_wait_per_work_item_is_kept_by_replacing_the_held_one() -> None:
    """The held wait, its schedule and the new wait settle in one batch.

    A WorkItem still holds at most one wait. The invariant is now kept by
    replacement rather than by refusing the registration: the batch retracts
    what was held and cancels its pending deadline before it registers what
    replaces it, so a reader of the log sees the old wait or the new one and
    never neither.
    """

    journal = _WorkJournal()
    item = journal.create_active_item("work-replace", ordinal=1)
    first = journal.register_message_wait(
        item,
        MessageMatch(reply_to=MessageId("question")),
        suffix="a",
        deadline_at=30.0,
    )
    first_schedule = ScheduleId(f"{item}-schedule-a")
    assert journal.schedules.require(first_schedule).phase is SchedulePhase.PENDING

    second = MessageId(f"{item}-wait-b")
    batch = journal.commit(
        decide_register_work_wait(
            RegisterWorkWait(
                run_id=_RUN,
                work_item_id=item,
                wait=MessageWorkWait(
                    matches=(MessageMatch(reply_to=MessageId("other")),),
                    deadline_at=OccurredAt(60.0),
                ),
                deadline_schedule_id=ScheduleId(f"{item}-schedule-b"),
                message_id=second,
                occurred_at=OccurredAt(4.0),
                schedule_message_id=MessageId(f"{item}-schedule-registered-b"),
            ),
            journal.work,
            journal.schedules,
        )
    )

    assert tuple(message.meta.name for message in batch) == (
        WORK_WAIT_WITHDRAWN,
        SCHEDULE_CANCELLED,
        WORK_WAIT_REGISTERED,
        SCHEDULE_REGISTERED,
    )
    assert batch[0].data.registration_id == first
    # The wait the item holds afterwards is the one registered last.
    held = journal.work.require(item).active_wait
    assert held is not None
    assert held.registration_id == second
    assert held.wait == MessageWorkWait(
        matches=(MessageMatch(reply_to=MessageId("other")),),
        deadline_at=OccurredAt(60.0),
    )
    # The replaced wait's deadline is cancelled with it, so it cannot fire,
    # and a fire command naming the replaced registration is refused.
    assert journal.schedules.require(first_schedule).phase is SchedulePhase.CANCELLED
    with pytest.raises(WorkTransitionError, match="registration does not exist"):
        decide_fire_work_deadline(
            FireWorkDeadline(
                work_item_id=item,
                registration_id=first,
                schedule_id=first_schedule,
                schedule_message_id=MessageId("replaced-schedule-fired"),
                work_message_id=MessageId("replaced-fired"),
                fired_at=OccurredAt(30.0),
            ),
            journal.work,
            journal.schedules,
        )


def test_registering_with_no_held_wait_replaces_nothing() -> None:
    journal = _WorkJournal()
    item = journal.create_active_item("work-first-wait", ordinal=1)

    batch = journal.commit(
        decide_register_work_wait(
            RegisterWorkWait(
                run_id=_RUN,
                work_item_id=item,
                wait=MessageWorkWait(
                    matches=(MessageMatch(reply_to=MessageId("question")),)
                ),
                message_id=MessageId(f"{item}-wait-a"),
                occurred_at=OccurredAt(3.0),
            ),
            journal.work,
            journal.schedules,
        )
    )

    assert tuple(message.meta.name for message in batch) == (WORK_WAIT_REGISTERED,)


@pytest.mark.parametrize("position", (1, 3, 4))
@pytest.mark.parametrize("operation", ("awaited", "other"))
@pytest.mark.parametrize("addressed", (False, True))
def test_completed_handle_wait_resolution_preserves_identity_and_position(
    position: int, operation: str, addressed: bool
) -> None:
    journal = _WorkJournal()
    item = journal.create_active_item("completed-handle", ordinal=1)
    match = awaited_handle_wait(
        (
            (
                OperationId("awaited"),
                ContextGoalIdentity(context_id=ContextId("context-review-r42"))
                if addressed
                else None,
            ),
        )
    ).matches[0]
    registration = journal.register_message_wait(item, match, suffix="again")
    ready = _handle_ready(operation)
    command = ResolveWorkWait(
        work_item_id=item,
        registration_id=registration,
        resolutions=(
            WorkWaitResolutionEntry(
                resolution_id=ready.meta.id,
                resolution_message=ready,
                resolution_position=LogPosition(position),
            ),
        ),
        registration_position=LogPosition(3),
        message_id=MessageId("completed-handle-resolved"),
        occurred_at=OccurredAt(5.0),
    )
    if operation == "other" or (not addressed and position <= 3):
        with pytest.raises(WorkTransitionError):
            decide_resolve_work_wait(
                command, journal.work, journal.schedules, views=agent_visible_views
            )
        assert journal.work.require(item).active_wait is not None
    else:
        journal.commit(
            decide_resolve_work_wait(
                command, journal.work, journal.schedules, views=agent_visible_views
            )
        )
        assert journal.work.require(item).active_wait is None
