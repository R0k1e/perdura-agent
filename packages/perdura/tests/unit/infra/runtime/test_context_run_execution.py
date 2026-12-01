"""Native execution traverses ContextActor, SQLite, receipts and recovery."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_definitions import fixture_delivery_policy, no_effective_skills
from helpers.context_execution import bind_responsible, read_responsible
from helpers.runtime_context import runtime_context
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.events import (
    FIRE_EVENT_TIMER,
    REGISTER_EVENT_SUBSCRIPTION,
    EventSubscription,
    EventSubscriptionOrigin,
    FireEventTimer,
    MsgActionSpec,
    RegisterEventSubscription,
    SubscriptionId,
    TimerAtSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.plugin.message_definition_package import (
    PinnedPluginMessageDefinitionPublicationLoader,
    ResourcePluginPackageReader,
)
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.actor.domain_command import ObserverPublishFailure
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.actor import ContextActor
from perdura.kernel.context.commands import AdmitRun
from perdura.kernel.context.current_state import (
    assemble_context_state,
    plan_initial_context_state,
)
from perdura.kernel.context.definitions import (
    ADMIT_RUN,
    context_command_definitions,
    context_message_definitions,
    select_context_resources,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
    CodeHistorySourceRange,
    CompactablePrefixMode,
)
from perdura.kernel.execution.models import (
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.step_report import STEP_REPORT, StepReport
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.resource.models import ResourceScope
from perdura.kernel.run.commands import (
    RecordStepExit,
    RunContinue,
    RunReturn,
    RunWait,
    StartRun,
    StartStep,
)
from perdura.kernel.run.definitions import (
    RECORD_STEP_EXIT,
    START_RUN,
    START_STEP,
)
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.messages import STEP_STARTED, StepStarted
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from returns.result import Result, Success

pytestmark = [pytest.mark.no_dashboard_release_input]


class _Observer:
    def publish(
        self, through_position: LogPosition
    ) -> Result[None, ObserverPublishFailure]:
        return Success(None)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mode", [StepMode.NORMAL, StepMode.MAINTENANCE, StepMode.COMPRESSION]
)
@pytest.mark.parametrize("finish", ["return", "wait", "stdout_wait"])
async def test_native_execution_return_and_wait_recover_the_exact_step(
    tmp_path: Path, mode: StepMode, finish: str
) -> None:
    context_id = ContextId("research")
    run_id = RunId("research-run")
    step_id = StepId("opaque-step")
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test"),
    )
    initial = ContextState(
        record=ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Research",
            goal="Durable goal",
            opened_message_id=MessageId("opened"),
        ),
    )
    initial = bind_responsible(initial)
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    install_context_message_presentations(
        registry=registry,
        guide_registry=MessageGuideContributionRegistry(),
        additional_presentations=(),
    )
    registry.close()
    definitions, installer = compose_effective_message_definition_registry(registry)
    commands = CommandDefinitionRegistry()
    for definition in context_command_definitions(
        StepExecutionConfig(runtime_operation_timeout_seconds=5),
        message_definitions=definitions,
        skill_is_effective=no_effective_skills,
        delivery_policies=fixture_delivery_policy,
    ):
        commands.register(definition)
    commands.close()
    path = tmp_path / "domain.db"
    log = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(context_id)),
        initial_plan=plan_initial_context_state(initial),
    )
    faults: list[BaseException] = []
    actor = ContextActor(
        message_log=log,
        initial_state=initial,
        commands=commands,
        message_definitions=definitions,
        publication_loader=PinnedPluginMessageDefinitionPublicationLoader(
            ResourcePluginPackageReader(
                state_selector=select_context_resources,
                store=ContentAddressedResourceStore(tmp_path / "resources"),
                scope=ResourceScope.CONTEXT,
            ),
            frozenset(),
        ),
        publication_installer=installer,
        observer=_Observer(),
        on_fault=faults.append,
        mailbox_capacity=4,
        shutdown_timeout_seconds=5,
    )
    async with actor.running():
        for index, identity in enumerate((run_id,)):
            await actor.ref.ask(
                Command(
                    command_id=CommandId(f"invoke-{index}"),
                    name=ADMIT_RUN,
                    data=AdmitRun(
                        invocation=RunInvocation(
                            context_id=context_id,
                            run_id=identity,
                            operation_id=OperationId(f"invoke-{index}"),
                        ),
                        lineage=ContextLineage(nodes=(actor.state.record,)),
                        message_id=MessageId(f"admitted-{index}"),
                        occurred_at=OccurredAt(index + 1),
                        source=source,
                        configuration=resolve_context(
                            ContextLineage(nodes=(actor.state.record,))
                        ),
                        responsible=read_responsible(actor.state),
                        system_recovery_ceiling=3,
                    ),
                ),
                deadline=create_local_deadline(5),
            )
        await actor.ref.ask(
            Command(
                command_id=CommandId("start"),
                name=START_RUN,
                data=StartRun(
                    context_id=context_id,
                    run_id=run_id,
                    message_id=MessageId("started"),
                    occurred_at=OccurredAt(3),
                    source=source,
                    opening_facts=RunOpeningFacts(),
                    opening_brief_message_ids=opening_brief_message_ids(
                        CommandId("actual-start-fixture")
                    ),
                ),
            ),
            deadline=create_local_deadline(5),
        )
        if mode is StepMode.COMPRESSION:
            prior = StepId("prior-step")
            await actor.ref.ask(
                Command(
                    command_id=CommandId("prior-start"),
                    name=START_STEP,
                    data=StartStep(
                        context_id=context_id,
                        run_id=run_id,
                        step_id=prior,
                        seq=StepSeq(0),
                        attempt=1,
                        inbox_message_ids=pending_inbox_ids_for_mode(
                            actor.state,
                            actor.state.run(run_id),
                            StepMode.NORMAL,
                            pending_lane_from(definitions),
                        ),
                        wake_message_ids=next_step_wake_message_ids(
                            actor.state,
                            actor.state.run(run_id),
                            pending_lane_from(definitions),
                            definitions,
                        ),
                        mode=StepMode.NORMAL,
                        message_id=MessageId("prior-started"),
                        occurred_at=OccurredAt(4),
                        source=source,
                    ),
                ),
                deadline=create_local_deadline(5),
            )
            output = StepOutput(value=None)
            await actor.ref.ask(
                Command(
                    command_id=CommandId("prior-exit"),
                    name=RECORD_STEP_EXIT,
                    data=RecordStepExit(
                        context_id=context_id,
                        run_id=run_id,
                        step_id=prior,
                        attempt=1,
                        terminal=StepTerminal(
                            kind=StepTerminalKind.COMPLETED, output=output, error=None
                        ),
                        transition=RunContinue(),
                        message_id=MessageId("prior-ended"),
                        occurred_at=OccurredAt(4),
                        source=source,
                        execution=StepExecutionRecord(
                            execution_ms=0.0,
                            canonical_code="pass",
                            runtime_context=runtime_context(
                                context_id=context_id, run_id=run_id, step_id=prior
                            ),
                            execution_result=output,
                            text_output=StepTextOutput(),
                        ),
                    ),
                ),
                deadline=create_local_deadline(5),
            )
        index = StepSeq(1 if mode is StepMode.COMPRESSION else 0)
        await actor.ref.ask(
            Command(
                command_id=CommandId("step"),
                name=START_STEP,
                data=StartStep(
                    context_id=context_id,
                    run_id=run_id,
                    step_id=step_id,
                    seq=index,
                    attempt=1,
                    inbox_message_ids=pending_inbox_ids_for_mode(
                        actor.state,
                        actor.state.run(run_id),
                        mode,
                        pending_lane_from(definitions),
                    ),
                    wake_message_ids=next_step_wake_message_ids(
                        actor.state,
                        actor.state.run(run_id),
                        pending_lane_from(definitions),
                        definitions,
                    ),
                    mode=mode,
                    code_history_compaction=CodeHistoryCompactionPlan(
                        source_step_range=CodeHistorySourceRange(
                            start_step_index=StepSeq(0), end_step_index=StepSeq(0)
                        ),
                        keep_steps=0,
                        mode=CompactablePrefixMode.RETAINED_TURNS_SUMMARY,
                        source_characters=len("pass"),
                    )
                    if mode is StepMode.COMPRESSION
                    else None,
                    message_id=MessageId("step-started"),
                    occurred_at=OccurredAt(5),
                    source=source,
                ),
            ),
            deadline=create_local_deadline(5),
        )
        result = PythonValueRef(python_value_id=PythonValueId("a" * 64))
        exit_command = Command(
            command_id=CommandId("exit"),
            name=RECORD_STEP_EXIT,
            data=RecordStepExit(
                context_id=context_id,
                run_id=run_id,
                step_id=step_id,
                attempt=1,
                terminal=StepTerminal(
                    kind=StepTerminalKind.COMPLETED,
                    output=StepOutput(value=result),
                    error=None,
                ),
                execution=StepExecutionRecord(
                    execution_ms=0.0,
                    canonical_code=(
                        "return 'x'"
                        if finish == "return"
                        else "assert True\nsuspend()"
                        if finish == "stdout_wait"
                        else "suspend()"
                    ),
                    assert_executed=finish == "stdout_wait",
                    runtime_context=runtime_context(
                        step_index=int(index),
                        context_id=context_id,
                        run_id=run_id,
                        step_id=step_id,
                    ),
                    execution_result=StepOutput(value=result),
                    text_output=StepTextOutput(
                        display="new observation" if finish == "stdout_wait" else "",
                        total_characters=len("new observation")
                        if finish == "stdout_wait"
                        else 0,
                    ),
                    code_history_compaction_result="x"
                    if mode is StepMode.COMPRESSION
                    else None,
                ),
                transition=RunReturn(value=result)
                if finish == "return"
                else RunWait(message_ids=()),
                message_id=MessageId("step-ended"),
                occurred_at=OccurredAt(6),
                source=source,
            ),
        )
        first = await actor.ref.ask(exit_command, deadline=create_local_deadline(5))
        retry = await actor.ref.ask(exit_command, deadline=create_local_deadline(5))
        assert retry == first
        started_frames = await log.read_by_name(
            STEP_STARTED, after=LogPosition(0), limit=100
        )
        assert len(started_frames) == (2 if mode is StepMode.COMPRESSION else 1)
        for _position, _version, started_message in started_frames:
            started = started_message.data
            assert isinstance(started, StepStarted)
            assert started.step.execution is None
            assert started.step.terminal is None
        idle_frames = await log.read_by_name(
            parse_message_name("run.idle"), after=LogPosition(0), limit=100
        )
        if mode is StepMode.NORMAL:
            assert len(idle_frames) == 1
            idle = idle_frames[0][2]
            assert idle.data.model_dump(mode="json") == {
                "context_id": str(context_id),
                "run_id": str(run_id),
                "step_id": str(step_id),
                "reason": "completed" if finish == "return" else "waiting",
            }
            assert idle.meta.caused_by == exit_command.data.message_id
        else:
            assert idle_frames == ()
        report_frames = await log.read_by_name(
            STEP_REPORT, after=LogPosition(0), limit=100
        )
        if mode is StepMode.NORMAL and finish == "stdout_wait":
            ((_position, _version, report_message),) = report_frames
            assert isinstance(report_message.data, StepReport)
            assert report_message.data.step_id == step_id
            assert report_message.data.text_output == "new observation"
            assert report_message.data.assert_executed is True
            assert report_message.meta.caused_by == exit_command.data.message_id
            # A parking Step's own output is read on its next wake, not one.
            assert (
                next_step_wake_message_ids(
                    actor.state,
                    actor.state.run(run_id),
                    pending_lane_from(definitions),
                    definitions,
                )
                == ()
            )
        expected_phase = (
            (RunPhase.SUCCEEDED if finish == "return" else RunPhase.WAITING)
            if mode is StepMode.NORMAL
            else RunPhase.RUNNING
        )
        assert actor.state.run(run_id).phase is expected_phase
        assert actor.state.record.goal == initial.record.goal
        assert actor.state.record.goal_signature == initial.record.goal_signature
        assert tuple(
            head for item in actor.state.work.items for head in item.results
        ) == tuple(item.results for item in initial.work.items)
        assert actor.state.step(step_id).terminal_message_id == MessageId("step-ended")
        if mode is StepMode.NORMAL and finish == "wait":
            await actor.ref.ask(
                Command(
                    command_id=CommandId("later-timer"),
                    name=REGISTER_EVENT_SUBSCRIPTION,
                    data=RegisterEventSubscription(
                        subscription=EventSubscription(
                            filesystem_source=None,
                            origin=EventSubscriptionOrigin.AGENT,
                            subscription_id=SubscriptionId("later-timer"),
                            owner_context_id=context_id,
                            source=TimerAtSource(fire_at=8),
                            action=MsgActionSpec(
                                text="Wake after immutable checkpoint"
                            ),
                        ),
                        event_message_id=MessageId("later-registered"),
                        schedule_message_id=MessageId("later-scheduled"),
                        occurred_at=OccurredAt(7),
                    ),
                ),
                deadline=create_local_deadline(5),
            )
            await actor.ref.ask(
                Command(
                    command_id=CommandId("later-fire"),
                    name=FIRE_EVENT_TIMER,
                    data=FireEventTimer(
                        schedule_id=actor.state.schedules.schedules[-1].schedule_id,
                        fired_at=OccurredAt(8),
                        schedule_message_id=MessageId("later-timer-fired"),
                        event_message_id=MessageId("later-event-fired"),
                        next_schedule_message_id=None,
                    ),
                ),
                deadline=create_local_deadline(5),
            )
            fire_id = MessageId("later-event-fired")
            later_id = RunId("later-execution")
            await actor.ref.ask(
                Command(
                    command_id=CommandId("later-admission"),
                    name=ADMIT_RUN,
                    data=AdmitRun(
                        invocation=RunInvocation(
                            context_id=context_id,
                            run_id=later_id,
                            operation_id=OperationId("later-wake"),
                            wake_message_id=fire_id,
                        ),
                        lineage=ContextLineage(nodes=(actor.state.record,)),
                        configuration=resolve_context(
                            ContextLineage(nodes=(actor.state.record,))
                        ),
                        responsible=read_responsible(actor.state),
                        message_id=MessageId("later-admitted"),
                        occurred_at=OccurredAt(8),
                        source=source,
                        system_recovery_ceiling=3,
                    ),
                ),
                deadline=create_local_deadline(5),
            )
            assert actor.state.run(run_id).phase is RunPhase.WAITING
            assert actor.state.run(later_id).phase is RunPhase.QUEUED
            assert actor.state.inbox.delivery_position(later_id, fire_id) is not None
            assert (
                await log.read_by_name(
                    parse_message_name("run.idle"), after=LogPosition(0), limit=100
                )
                == idle_frames
            )
        committed = actor.state
    assert faults == []
    reopened = await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(context_id)),
    )
    try:
        recovered = assemble_context_state(await reopened.read_complete_state())
        assert recovered == committed
        assert (
            await reopened.read_by_name(STEP_STARTED, after=LogPosition(0), limit=100)
            == started_frames
        )
        assert (
            await reopened.read_by_name(
                parse_message_name("run.idle"), after=LogPosition(0), limit=100
            )
            == idle_frames
        )
        assert (
            await reopened.read_by_name(STEP_REPORT, after=LogPosition(0), limit=100)
            == report_frames
        )
        assert recovered.step(step_id).run_id == run_id
        recovered_execution = recovered.step(step_id).execution
        assert recovered_execution is not None
        assert recovered_execution.assert_executed is (finish == "stdout_wait")
        assert recovered.run(run_id).step_ids == (
            (StepId("prior-step"), step_id)
            if mode is StepMode.COMPRESSION
            else (step_id,)
        )
    finally:
        await reopened.close()
