"""Native Step admission settles Message waits and releases their deadlines.

The first contract also traverses HTTP Context creation, ContextActor/SQLite,
canonical wait registration, parking, a real posted reply and fresh execution
admission into the next PythonRuntimeActor Step. It is not a Host.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack, asynccontextmanager
from multiprocessing.connection import Connection
from pathlib import Path

import aiosqlite
import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.compound_context_facts import observations
from helpers.context_definitions import context_commands, context_message_registry
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.native_active_run import native_active_run
from helpers.native_external_runs import native_external_runs
from helpers.native_run_execution import (
    NativeExecutionProjection,
    build_native_execution_supervisor,
)
from helpers.python_values import python_value_ref
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED, AgentViewContext
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context import reduced_message
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    WorkChangeLine,
    WorkChangeTransition,
)
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    reduce_schedule_message,
)
from perdura.kernel.context.scheduling.models import (
    ScheduleId,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRecord,
    ScheduleState,
    WorkDeadlineTarget,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import (
    COMPLETE_WORK,
    CREATE_WORK,
    REGISTER_WORK_WAIT,
    START_WORK,
)
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
    CreateWorkItem,
    RegisterWorkWait,
    StartWorkItem,
    WorkItemRecord,
    WorkPhase,
    WorkState,
    WorkWaitRegistration,
    WorkWaitResolved,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.wait import MessageMatch, MessageWorkWait
from perdura.kernel.execution.agent_projection import (
    inbox_communication_messages,
    parent_previews,
)
from perdura.kernel.execution.directives import StepExecutionReport
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepCompletedExit,
    StepExitKind,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.python_runtime_actor import PythonRuntimeActor
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.run.admission_wait_facts import (
    admission_wait_anchor,
    admission_wait_id,
)
from perdura.kernel.run.commands import RecordStepExit, RunReturn, RunWait, StartStep
from perdura.kernel.run.definitions import RECORD_STEP_EXIT, START_STEP
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.inbox_models import (
    RunInboxDelivery,
    RunInboxFrame,
)
from perdura.kernel.run.inbox_projection import deliverable_pending, project_run_inbox
from perdura.kernel.run.messages import STEP_STARTED, StepStarted
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
    WorkItemId,
)
from pydantic import BaseModel

_CONTEXT_ID = LONG_CONTEXT_ID
_RUN_ID = RunId("run-0")


def _base_state():
    recorded = long_context(runs=1, steps_per_run=2, messages_per_run=0).state
    run = recorded.run(_RUN_ID).model_copy(
        update={
            "step_ids": (),
            "phase": RunPhase.RUNNING,
            "attempt": AttemptOrdinal(1),
            "transition_message_id": _ENABLING_ID,
            "transitioned_at": _ENABLED_AT,
        }
    )
    return ContextState(
        record=recorded.record,
        communication=recorded.communication,
        runs=(run,),
        log_position=LogPosition(1),
    )


def _project(state, messages):
    for index, message in enumerate(messages, start=int(state.log_position) + 1):
        position = LogPosition(index)
        state = state.model_copy(
            update={
                "inbox": project_run_inbox(
                    state,
                    position=position,
                    schema_version=SchemaVersion(1),
                    message=message,
                    definitions=context_message_registry(),
                ),
                "log_position": position,
            }
        )
    return state


def _registry():
    registry = CommandDefinitionRegistry()
    for definition in context_commands(
        StepExecutionConfig(runtime_operation_timeout_seconds=2)
    ):
        registry.register(definition)
    registry.close()
    return registry


def _admission(state, command_id="admit-native-wait"):
    run = state.run(_RUN_ID)
    lane = pending_lane_from(context_message_registry())
    return Command(
        command_id=CommandId(command_id),
        name=START_STEP,
        data=StartStep(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            step_id=StepId("native-next-step"),
            seq=state.next_step_seq(),
            attempt=run.attempt,
            inbox_message_ids=pending_inbox_ids_for_mode(
                state, run, StepMode.NORMAL, lane
            ),
            wake_message_ids=next_step_wake_message_ids(
                state, run, lane, context_message_registry()
            ),
            message_id=MessageId("native-step-started"),
            occurred_at=_ENABLED_AT,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:native-wait"),
            ),
        ),
    )


_CHANNEL_ID = operator_channel_id(_CONTEXT_ID)
_WORK_ITEM_ID = WorkItemId("work-1")
_REGISTRATION_ID = MessageId("wait-registered")
_REQUEST_ID = MessageId("request-1")
_RESPONSE_ID = MessageId("response-1")
_ENABLING_ID = MessageId("run-started")
_NOTICE_ID = MessageId("wait-deadline-noticed")
_SCHEDULE_ID = ScheduleId("work-1-deadline")
_DEADLINE_AT = OccurredAt(30.0)
_ENABLED_AT = OccurredAt(2.0)


def _runtime_message(
    message_id: MessageId,
    name: MessageName,
    data: BaseModel,
    at: float,
    *,
    reply_to: MessageId | None = None,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=message_id,
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:bounded-wait-admission"),
            ),
            at=OccurredAt(at),
            reply_to=reply_to,
        ),
        data=data,
    )


def _work(*, deadline_at: OccurredAt | None) -> WorkState:
    return WorkState(
        items=(
            WorkItemRecord(
                work_item_id=_WORK_ITEM_ID,
                context_id=_CONTEXT_ID,
                goal="await the operator's approval",
                phase=WorkPhase.ACTIVE,
                origin=WorkItemOrigin.AGENT,
                active_wait=WorkWaitRegistration(
                    run_id=_RUN_ID,
                    registration_id=_REGISTRATION_ID,
                    registration_position=LogPosition(1),
                    wait=MessageWorkWait(
                        matches=(MessageMatch(reply_to=_REQUEST_ID),),
                        deadline_at=deadline_at,
                    ),
                ),
            ),
        )
    )


def _schedules(*, pending: bool) -> ScheduleState:
    if not pending:
        return ScheduleState()
    return ScheduleState(
        schedules=(
            ScheduleRecord(
                schedule_id=_SCHEDULE_ID,
                purpose=SchedulePurpose.WORK_DEADLINE,
                due_at=_DEADLINE_AT,
                target=WorkDeadlineTarget(
                    registration_id=_REGISTRATION_ID,
                    work_item_id=_WORK_ITEM_ID,
                ),
                phase=SchedulePhase.PENDING,
            ),
        )
    )


def _state(*, bounded):
    state = _base_state().model_copy(
        update={
            "work": _work(deadline_at=_DEADLINE_AT if bounded else None),
            "schedules": _schedules(pending=bounded),
        }
    )
    response = _runtime_message(
        _RESPONSE_ID,
        MESSAGE_POSTED,
        MessagePosted(
            origin=None,
            channel_id=_CHANNEL_ID,
            sender_endpoint_id=dashboard_endpoint_id(_CONTEXT_ID),
            content=TextMessageContent(kind=MessageContentKind.TEXT, text="approved"),
            attachments=(),
        ),
        1.5,
        reply_to=_REQUEST_ID,
    )
    communication = state.communication.model_copy(
        update={
            "messages": (
                PostedCommunicationMessage(
                    origin=None,
                    message_id=_RESPONSE_ID,
                    channel_id=_CHANNEL_ID,
                    sender_endpoint_id=dashboard_endpoint_id(_CONTEXT_ID),
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text="approved"
                    ),
                    attachments=(),
                    reply_to=_REQUEST_ID,
                    occurred_at=OccurredAt(1.5),
                ),
            )
        }
    )
    return _project(
        state.model_copy(update={"communication": communication}), (response,)
    )


@pytest.mark.anyio
async def test_admitting_a_step_cancels_the_settled_bounded_waits_deadline(
    tmp_path,
) -> None:
    """The satisfied bounded wait releases its Schedule in the same batch.

    Without the cancellation the Schedule stays pending and fires at the
    deadline, so a wait that was already satisfied still costs its whole
    timeout.
    """

    await _exercise_bounded_wait(tmp_path)


async def _exercise_bounded_wait(
    tmp_path: Path, crash: tuple[Connection, str] | None = None
) -> None:
    state = _state(bounded=True)

    committed = _registry().decide(_admission(state), state)

    assert tuple(message.meta.name for message in observations(committed)) == (
        SCHEDULE_CANCELLED,
        CONTEXT_CHANGED,
        STEP_STARTED,
    )
    cancellation = next(
        message for message in committed if message.meta.name == SCHEDULE_CANCELLED
    )
    schedules = reduce_schedule_message(state.schedules, cancellation)
    assert schedules.require(_SCHEDULE_ID).phase is SchedulePhase.CANCELLED

    async with native_active_run(tmp_path) as (opened, owner, run_id, initial_step):
        source = RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test:native-bounded-through"),
        )
        channel = operator_channel_id(owner)

        async def submit(name, data, key):
            return await opened.commands.submit(
                owner,
                Command(command_id=CommandId(key), name=name, data=data),
                deadline=actor_test_deadline(),
            )

        await submit(
            POST_MESSAGE,
            PostCommunicationMessage(
                channel_id=channel,
                sender_endpoint_id=context_endpoint_id(owner),
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text="Approve the download"
                ),
                attachments=(),
                message_id=_REQUEST_ID,
                occurred_at=OccurredAt(6),
                reply_to=None,
                origin=None,
            ),
            "request",
        )
        await submit(
            CREATE_WORK,
            CreateWorkItem(
                context_id=owner,
                run_id=run_id,
                step_id=initial_step,
                work_item_id=_WORK_ITEM_ID,
                goal="await the operator's approval",
                initial_refs=(_REQUEST_ID,),
                origin=WorkItemOrigin.AGENT,
                message_id=MessageId("work-created"),
                occurred_at=OccurredAt(7),
            ),
            "create-work",
        )
        await submit(
            START_WORK,
            StartWorkItem(
                run_id=run_id,
                step_id=initial_step,
                work_item_id=_WORK_ITEM_ID,
                message_id=MessageId("work-started"),
                occurred_at=OccurredAt(8),
            ),
            "start-work",
        )
        await submit(
            REGISTER_WORK_WAIT,
            RegisterWorkWait(
                run_id=run_id,
                work_item_id=_WORK_ITEM_ID,
                wait=MessageWorkWait(
                    matches=(MessageMatch(reply_to=_REQUEST_ID),),
                    deadline_at=_DEADLINE_AT,
                ),
                deadline_schedule_id=_SCHEDULE_ID,
                schedule_message_id=MessageId("deadline-registered"),
                message_id=_REGISTRATION_ID,
                occurred_at=OccurredAt(9),
            ),
            "register-wait",
        )
        registered = await opened.contexts.snapshot(owner)
        registration = registered.work.require(_WORK_ITEM_ID).active_wait
        assert registration is not None
        assert registration.run_id == run_id
        assert registration.registration_position is not None
        registered_fact = await opened.contexts.read_after(
            owner, LogPosition(registration.registration_position - 1), limit=1
        )
        assert registered_fact[0][2].meta.id == _REGISTRATION_ID
        run = registered.run(run_id)
        await submit(
            RECORD_STEP_EXIT,
            RecordStepExit(
                context_id=owner,
                run_id=run_id,
                step_id=initial_step,
                attempt=run.attempt,
                terminal=StepTerminal(
                    kind=StepTerminalKind.COMPLETED,
                    output=StepOutput(value=None),
                    error=None,
                ),
                transition=RunWait(message_ids=()),
                message_id=MessageId("parked"),
                occurred_at=OccurredAt(10),
                source=source,
            ),
            "park",
        )
        parked = await opened.contexts.snapshot(owner)
        assert parked.run(run_id).phase is RunPhase.WAITING
        await submit(
            POST_MESSAGE,
            PostCommunicationMessage(
                channel_id=channel,
                sender_endpoint_id=dashboard_endpoint_id(owner),
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text="approved"
                ),
                attachments=(),
                message_id=_RESPONSE_ID,
                occurred_at=OccurredAt(11),
                reply_to=_REQUEST_ID,
                origin=None,
            ),
            "answer",
        )
        await opened.conversation.dispatch_pending_context_conversation(owner)
        arrived = await opened.contexts.snapshot(owner)
        resumed_run_id = arrived.runs[-1].invocation.run_id
        assert resumed_run_id != run_id
        assert arrived.run(run_id).phase is RunPhase.WAITING
        (received_reply,) = tuple(
            item
            for item in arrived.conversation_inputs
            if item.source_message_id == _RESPONSE_ID
        )
        assert received_reply.assigned_run_id == resumed_run_id
        lane = pending_lane_from(
            opened.contexts.artifacts_for(owner).message_definitions
        )
        assert received_reply.message_id in next_step_wake_message_ids(
            arrived,
            arrived.run(resumed_run_id),
            lane,
            opened.contexts.artifacts_for(owner).message_definitions,
        )
        directives = []
        completed = anyio.Event()

        class Executor:
            async def execute(self, directive, *, execution_deadline):
                directives.append(directive)
                admitted = await opened.contexts.snapshot(owner)
                assert admitted.work.require(_WORK_ITEM_ID).active_wait is None
                assert (
                    admitted.schedules.require(_SCHEDULE_ID).phase
                    is SchedulePhase.CANCELLED
                )
                await submit(
                    COMPLETE_WORK,
                    CompleteWorkItem(
                        run_id=resumed_run_id,
                        step_id=directive.step_id,
                        work_item_id=_WORK_ITEM_ID,
                        message_id=MessageId("work-completed"),
                        occurred_at=OccurredAt(13),
                    ),
                    "complete-work",
                )
                value = python_value_ref("native-wait-result")
                return StepExecutionReport(
                    exit=StepCompletedExit(
                        kind=StepExitKind.COMPLETED, output=StepOutput(value=value)
                    ),
                    transition=RunReturn(value=value),
                )

            async def close(self):
                pass

        @asynccontextmanager
        async def runtime(*, activation, filesystem):
            async with PythonRuntimeActor.running(
                executor=Executor(), mailbox_capacity=4, clock=lambda: OccurredAt(12)
            ) as actor:
                yield actor

        async def complete(run):
            if run.invocation.run_id == resumed_run_id:
                completed.set()

        async def retained_front(*, state, step_id):
            return None

        class Projection(NativeExecutionProjection):
            def context(self, *, state, step, filesystem, settings):
                return AgentViewContext(
                    bounded_parent_previews=parent_previews(
                        state, inbox_communication_messages(state, step)
                    ),
                    endpoint_authorities=state.communication.endpoint_authority_bindings(),
                    viewer_endpoint_id=state.run(step.run_id).responsible_endpoint_id,
                )

        with ExitStack() as resources:
            if crash is not None:
                connection, cut = crash
                patch = resources.enter_context(pytest.MonkeyPatch.context())
                original_commit = aiosqlite.Connection.commit

                async def commit_at_admission(database):
                    rows = await database.execute_fetchall(
                        "SELECT data_json FROM message_log WHERE name = ?",
                        (STEP_STARTED,),
                    )
                    anchored = any(
                        json.loads(decode_payload_bytes(payload)).get(
                            "wait_resolutions"
                        )
                        for (payload,) in rows
                    )
                    if anchored and cut == "before-commit":
                        hold_host_at_cut(connection, str(owner).encode())
                    await original_commit(database)
                    if anchored and cut == "after-commit":
                        hold_host_at_cut(connection, str(owner).encode())

                patch.setattr(aiosqlite.Connection, "commit", commit_at_admission)
                project = reduced_message.project_run_inbox

                def project_at_admission(context, **observation):
                    message = observation["message"]
                    scoped = (
                        message.meta.caused_by is not None
                        and admission_wait_anchor(message.meta.caused_by) is not None
                    )
                    is_notice = message.meta.name == CONTEXT_CHANGED and scoped
                    if is_notice and cut == "before-notice":
                        hold_host_at_cut(connection, str(owner).encode())
                    inbox = project(context, **observation)
                    if is_notice and cut == "after-notice":
                        hold_host_at_cut(connection, str(owner).encode())
                    return inbox

                patch.setattr(
                    reduced_message, "project_run_inbox", project_at_admission
                )

            async with build_native_execution_supervisor(
                opened.contexts,
                tmp_path,
                runtime,
                complete,
                owner=owner,
                clock=lambda: OccurredAt(12),
                configurations=opened.configurations,
                projection_factory=lambda *, run: Projection(),
                retained_front=retained_front,
            ) as execution:
                await execution.start(owner)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await completed.wait()
        settled = await opened.contexts.snapshot(owner)
        assert settled.run(resumed_run_id).phase is RunPhase.SUCCEEDED, settled.run(
            resumed_run_id
        ).error
        assert len(directives) == 1
        assert settled.run(run_id).phase is RunPhase.WAITING
        assert len(settled.steps_of(run_id)) == 1
        steps = settled.steps_of(resumed_run_id)
        assert len(steps) == 1
        assert steps[0].seq == settled.step(initial_step).seq + 1
        assert received_reply.message_id in steps[0].inbox_message_ids
        assert received_reply.message_id in steps[0].wake_message_ids
        frames = await opened.contexts.read_after(
            owner, arrived.log_position, limit=100
        )
        observed = observations(message for _, _, message in frames)
        names = tuple(message.meta.name for message in observed)
        start_index = names.index(STEP_STARTED)
        assert names[start_index - 2 : start_index + 1] == (
            SCHEDULE_CANCELLED,
            CONTEXT_CHANGED,
            STEP_STARTED,
        )
        started_fact = observed[start_index].data
        assert isinstance(started_fact, StepStarted)
        (entry,) = started_fact.wait_resolutions
        resolution = entry.data
        assert isinstance(resolution, WorkWaitResolved)
        assert resolution.registration_id == _REGISTRATION_ID
        assert resolution.resolution_ids == (_RESPONSE_ID,)
        assert settled.schedules.require(_SCHEDULE_ID).phase is SchedulePhase.CANCELLED


def _kill_admission(root: Path, connection: Connection, cut: str) -> None:
    asyncio.run(_exercise_bounded_wait(root, (connection, cut)))


@pytest.mark.anyio
@pytest.mark.parametrize(
    "cut", ["before-notice", "after-notice", "before-commit", "after-commit"]
)
async def test_killing_step_admission_keeps_the_wait_and_step_atomic(
    tmp_path: Path, cut: str
) -> None:
    owner = ContextId((await kill_host_at_cut(_kill_admission, tmp_path, cut)).decode())
    async with native_external_runs(tmp_path, recover=True) as reopened:
        state = await reopened.contexts.snapshot(owner)
        wait = state.work.require(_WORK_ITEM_ID).active_wait
        schedule = state.schedules.require(_SCHEDULE_ID)
        if cut != "after-commit":
            assert wait is not None
            assert schedule.phase is SchedulePhase.PENDING
            assert len(state.steps) == 1
        else:
            assert wait is None
            assert schedule.phase is SchedulePhase.CANCELLED
            assert len(state.steps) == 2
            step = max(state.steps, key=lambda record: record.seq)
            assert _RESPONSE_ID in step.inbox_message_ids
            assert step.work_item_ids == (_WORK_ITEM_ID,), tuple(
                state.inbox.frame(identity).meta for identity in step.wake_message_ids
            )
            locator = admission_wait_id(step.started_message_id, 0)
            located = await reopened.contexts.get_message(owner, locator)
            assert located is not None
            assert located[2].meta.id == locator
            assert isinstance(located[2].data, WorkWaitResolved)
            assert located[2].data.resolution_ids == (_RESPONSE_ID,)
            [notice] = [
                state.inbox.frame(identity)
                for identity in step.inbox_message_ids
                if state.inbox.frame(identity).meta.caused_by == locator
            ]
            view = await reopened.contexts.get_message(owner, notice.message_id)
            assert view is not None and view[2].meta.caused_by == locator
            assert view[2].meta.name == CONTEXT_CHANGED


def test_the_deadline_cancellations_identity_is_derived_not_invented() -> None:
    """Re-deciding the same admission mints the same Message identities.

    The batch is committed under one Command identity, so a retry of that
    Command has to reproduce every Message id in it -- including the
    cancellation's, which the resolution derives as its own sibling.
    """

    state = _state(bounded=True)
    registry = _registry()

    first = registry.decide(_admission(state), state)
    second = registry.decide(_admission(state), state)

    assert tuple(message.meta.id for message in first) == tuple(
        message.meta.id for message in second
    )
    identities = tuple(message.meta.id for message in first)
    assert len(frozenset(identities)) == len(identities)


def test_admitting_a_step_after_an_unbounded_wait_cancels_nothing() -> None:
    """A wait registered without a timeout holds no Schedule to release."""

    state = _state(bounded=False)

    committed = _registry().decide(_admission(state), state)

    assert tuple(message.meta.name for message in observations(committed)) == (
        CONTEXT_CHANGED,
        STEP_STARTED,
    )


def _notice(registration_id: MessageId) -> Message:
    """One pending `job.changed` about a wait outcome of this Task's item."""

    return _runtime_message(
        _NOTICE_ID,
        CONTEXT_CHANGED,
        ContextChanged(
            lines=(
                WorkChangeLine(
                    transition=WorkChangeTransition.WAIT_DEADLINE_NOTICED,
                    goal="await the operator's approval",
                    owner_context_id=_CONTEXT_ID,
                    work_item_id=_WORK_ITEM_ID,
                    registration_id=registration_id,
                ),
            )
        ),
        1.8,
    )


def _state_with_pending_notice(registration_id: MessageId) -> ContextState:
    """The bounded-wait state, plus one unread notice about `registration_id`.

    The delivery is placed directly rather than projected, because what is
    under test is what Step admission selects from the inbox it is given.
    """

    state = _state(bounded=True)
    notice = _notice(registration_id)
    position = LogPosition(state.log_position + 1)
    inbox = state.inbox.model_copy(
        update={
            "frames": (
                *state.inbox.frames,
                RunInboxFrame(
                    message_id=notice.meta.id,
                    schema_version=SchemaVersion(1),
                    meta=notice.meta,
                    payload=notice.data.model_dump(mode="json"),
                ),
            ),
            "deliveries": (
                *state.inbox.deliveries,
                RunInboxDelivery(
                    run_id=_RUN_ID,
                    message_id=notice.meta.id,
                    position=position,
                ),
            ),
        }
    )
    return state.model_copy(update={"inbox": inbox, "log_position": position})


@pytest.mark.parametrize(
    ("named_registration", "in_the_step"),
    [(_REGISTRATION_ID, True), (MessageId("wait-registered-earlier"), False)],
)
def test_the_admitted_step_reads_exactly_the_deliverable_pending_deliveries(
    named_registration: MessageId,
    in_the_step: bool,
) -> None:
    """WAIT-STALE-002 and WAIT-STALE-003 at the Step admission boundary.

    Before admission only the held registration's deadline notice is
    deliverable. Admission settles that wait first, so either deadline notice
    is obsolete when the Step reserves its inputs; the matching reply remains.
    """

    state = _state_with_pending_notice(named_registration)

    committed = _registry().decide(_admission(state), state)

    started_fact = StepStarted.model_validate(
        next(message for message in committed if message.meta.name == STEP_STARTED).data
    )
    started = started_fact.step
    deliverable = deliverable_pending(state, state.run(_RUN_ID))
    assert (_NOTICE_ID in tuple(d.message_id for d in deliverable)) is in_the_step
    (entry,) = started_fact.wait_resolutions
    resolution = entry.data
    assert isinstance(resolution, WorkWaitResolved)
    assert resolution.registration_id == _REGISTRATION_ID
    assert started.inbox_message_ids == tuple(
        delivery.message_id
        for delivery in deliverable
        if delivery.message_id != _NOTICE_ID
    )
    assert _RESPONSE_ID in started.inbox_message_ids
    woken_on = started.wake_message_ids
    assert woken_on is not None
    assert _RESPONSE_ID in woken_on
    assert _NOTICE_ID not in woken_on


pytestmark = pytest.mark.contract_family("runtime.execution")
