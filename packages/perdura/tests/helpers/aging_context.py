"""Drive one Context's wakes through a real ContextActor on SQLite.

The commands are the ones the Host submits: a timer event fires, the wake it
causes is admitted and started, and the execution either reads its input in
one Step and returns or fails before reading anything.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import StepOperationOrigin, SyscallRequest
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.events import (
    FIRE_EVENT_TIMER,
    REGISTER_EVENT_SUBSCRIPTION,
    EventSubscription,
    EventSubscriptionOrigin,
    FireEventTimer,
    RegisterEventSubscription,
    SubscriptionId,
    TimerAtSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log.run_configuration import (
    read_stored_run_configuration,
)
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
    assemble_current_context_state,
    plan_initial_context_state,
)
from perdura.kernel.context.definitions import (
    ADMIT_RUN,
    context_message_definitions,
    select_context_resources,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.scheduling.models import SchedulePhase
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
)
from perdura.kernel.execution.agent_prompt_segments import (
    ContextPrefix,
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL, PARSER_VERSION
from perdura.kernel.execution.step_interruption import (
    derive_step_execution_evidence,
)
from perdura.kernel.execution.step_prompt_record import (
    derive_step_prompt_record,
    recorded_definition_segment,
)
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.resource.models import ResourceScope
from perdura.kernel.run.commands import FailRun, RecordStepExit, RunReturn
from perdura.kernel.run.definitions import FAIL_RUN, RECORD_STEP_EXIT
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.syscall.step_decision_command import (
    RECORD_STEP_DECISION_REQUEST,
    RecordStepDecisionRequest,
    digest_retained_input,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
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
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)
from returns.result import Result, Success

from helpers.context_definitions import fixture_delivery_policy, no_effective_skills
from helpers.context_execution import bind_responsible, read_responsible
from helpers.historical_step_commands import (
    START_RUN,
    START_STEP,
    RunOpeningFacts,
    StartRun,
    StartStep,
    opening_brief_message_ids,
)
from helpers.historical_step_commands import (
    historical_context_command_definitions as context_command_definitions,
)
from helpers.runtime_context import runtime_context

CONTEXT_ID = ContextId("aging-personal")
SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("inbox-aging-probe"),
)


class _Observer:
    def publish(
        self, through_position: LogPosition
    ) -> Result[None, ObserverPublishFailure]:
        del through_position
        return Success(None)


def decision_snapshot(label: str) -> AgentPromptSnapshot:
    """A prompt whose mailbox text differs with `label`, as each Step's does."""

    return AgentPromptSnapshot(
        definition_change_pending=False,
        observation_is_call_result=False,
        current_step_index=None,
        dashboard_assembly=None,
        current_visible_messages=(),
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content="system",
        context_prefix=ContextPrefix(
            sections=(
                {
                    "kind": "context",
                    "title": "Context",
                    "body": "{}",
                    "placement": SectionPlacement.DEFINITION,
                },
            ),
        ),
        retained_turns=(),
        current_mailbox_content=f"user {label} " + "text " * 40,
        current_inbox_message_ids=(),
        timezone_policy=TimezonePolicy(),
    )


@dataclass
class AgingContext:
    """One open Context and the commands that wake it.

    Each command method returns how long its commit took, in milliseconds.
    """

    actor: ContextActor
    definitions: EffectiveMessageDefinitionRegistry
    clock: int = 1

    def tick(self) -> OccurredAt:
        self.clock += 1
        return OccurredAt(self.clock)

    @property
    def state(self) -> ContextState:
        return self.actor.state

    async def ask(self, command_id: str, name: CommandName, data: object) -> float:
        start = perf_counter()
        await self.actor.ref.ask(
            Command(command_id=CommandId(command_id), name=name, data=data),
            deadline=create_local_deadline(60),
        )
        return (perf_counter() - start) * 1000

    async def fire(self, label: str) -> tuple[MessageId, float]:
        """Register a one-shot timer and fire it; the time is the firing's."""

        await self.register_timer(label)
        return await self.fire_timer(label)

    async def register_timer(self, label: str) -> float:
        at = self.tick()
        return await self.ask(
            f"{label}-subscribe",
            REGISTER_EVENT_SUBSCRIPTION,
            RegisterEventSubscription(
                subscription=EventSubscription(
                    filesystem_source=None,
                    origin=EventSubscriptionOrigin.AGENT,
                    subscription_id=SubscriptionId(f"{label}-timer"),
                    owner_context_id=CONTEXT_ID,
                    source=TimerAtSource(fire_at=at + 1),
                ),
                event_message_id=MessageId(f"{label}-registered"),
                schedule_message_id=MessageId(f"{label}-scheduled"),
                occurred_at=at,
            ),
        )

    async def fire_timer(self, label: str) -> tuple[MessageId, float]:
        fired = MessageId(f"{label}-event")
        elapsed = await self.ask(
            f"{label}-fire",
            FIRE_EVENT_TIMER,
            FireEventTimer(
                schedule_id=next(
                    schedule.schedule_id
                    for schedule in self.state.schedules.schedules
                    if schedule.phase is SchedulePhase.PENDING
                ),
                fired_at=self.tick(),
                schedule_message_id=MessageId(f"{label}-fired"),
                event_message_id=fired,
                next_schedule_message_id=None,
            ),
        )
        return fired, elapsed

    async def admit(
        self, label: str, wake: MessageId, *, settings: ExecutionSettings | None = None
    ) -> tuple[RunId, float]:
        run_id = RunId(f"{label}-run")
        lineage = ContextLineage(nodes=(self.state.record,))
        elapsed = await self.ask(
            f"{label}-admit",
            ADMIT_RUN,
            AdmitRun(
                invocation=RunInvocation(
                    context_id=CONTEXT_ID,
                    run_id=run_id,
                    operation_id=OperationId(f"{label}-wake"),
                    wake_message_id=wake,
                ),
                lineage=lineage,
                configuration=resolve_context(
                    lineage, defaults=settings or ExecutionSettings()
                ),
                responsible=read_responsible(self.state),
                message_id=MessageId(f"{label}-admitted"),
                occurred_at=self.tick(),
                source=SOURCE,
                system_recovery_ceiling=3,
            ),
        )
        return run_id, elapsed

    async def start(self, label: str, run_id: RunId) -> None:
        await self.ask(
            f"{label}-start",
            START_RUN,
            StartRun(
                context_id=CONTEXT_ID,
                run_id=run_id,
                message_id=MessageId(f"{label}-started"),
                occurred_at=self.tick(),
                source=SOURCE,
                opening_facts=RunOpeningFacts(),
                opening_brief_message_ids=opening_brief_message_ids(
                    CommandId(f"{label}-start")
                ),
            ),
        )

    async def record_decision(self, label: str, run_id: RunId, step_id: StepId) -> None:
        """Commit the decision request of one started Step, with its prompt."""

        operation_id = OperationId(
            derive_operation_id(
                step_id=str(step_id), operation_ordinal=DECISION_OPERATION_ORDINAL
            )
        )
        snapshot = decision_snapshot(label)
        await self.ask(
            f"{label}-decision-request",
            RECORD_STEP_DECISION_REQUEST,
            RecordStepDecisionRequest(
                operation_id=operation_id,
                context_id=CONTEXT_ID,
                run_id=run_id,
                origin=StepOperationOrigin(step_id=step_id),
                request=SyscallRequest(
                    name=MODEL_INFER_SYSCALL,
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={
                        "driver": self.state.run(run_id).driver.model_dump(mode="json"),
                        "parser_version": PARSER_VERSION,
                    },
                ),
                retained_input_sha256=digest_retained_input(
                    snapshot.model_dump(mode="json")
                ),
                prompt=derive_step_prompt_record(snapshot, step_id=step_id),
                definition=recorded_definition_segment(snapshot).model_dump(
                    mode="json"
                ),
                message_id=MessageId(f"{label}-decision-requested"),
                occurred_at=self.tick(),
                deadline_at=None,
            ),
        )

    async def read_and_return(
        self, label: str, run_id: RunId, *, decided: bool = False
    ) -> None:
        lane = pending_lane_from(self.definitions)
        run = self.state.run(run_id)
        step_id = StepId(f"{label}-step")
        await self.ask(
            f"{label}-step",
            START_STEP,
            StartStep(
                context_id=CONTEXT_ID,
                run_id=run_id,
                step_id=step_id,
                seq=StepSeq(len(self.state.steps)),
                attempt=1,
                inbox_message_ids=pending_inbox_ids_for_mode(
                    self.state, run, StepMode.NORMAL, lane
                ),
                wake_message_ids=next_step_wake_message_ids(
                    self.state, run, lane, self.definitions
                ),
                message_id=MessageId(f"{label}-step-started"),
                occurred_at=self.tick(),
                source=SOURCE,
            ),
        )
        if decided:
            await self.record_decision(label, run_id, step_id)
        value = PythonValueRef(python_value_id=PythonValueId("a" * 64))
        output = StepOutput(value=value)
        await self.ask(
            f"{label}-exit",
            RECORD_STEP_EXIT,
            RecordStepExit(
                context_id=CONTEXT_ID,
                run_id=run_id,
                step_id=step_id,
                attempt=1,
                terminal=StepTerminal(
                    kind=StepTerminalKind.COMPLETED, output=output, error=None
                ),
                execution=StepExecutionRecord(
                    execution_ms=0.0,
                    canonical_code="return 'x'",
                    runtime_context=runtime_context(
                        step_index=len(self.state.steps) - 1,
                        context_id=CONTEXT_ID,
                        run_id=run_id,
                        step_id=step_id,
                    ),
                    execution_result=output,
                    text_output=StepTextOutput(),
                ),
                transition=RunReturn(value=value),
                message_id=MessageId(f"{label}-step-ended"),
                occurred_at=self.tick(),
                source=SOURCE,
            ),
        )

    async def fail(self, label: str, run_id: RunId) -> float:
        return await self.ask(
            f"{label}-fail",
            FAIL_RUN,
            FailRun(
                context_id=CONTEXT_ID,
                run_id=run_id,
                error=RunFailure(
                    category=ErrorCategory.SANDBOX_FAILED,
                    developer=DeveloperDiagnostic(summary="wake failed"),
                    agent_sentence="This Agent did not complete.",
                    exit_code=1,
                ),
                origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
                execution_evidence=derive_step_execution_evidence(
                    (), decision=None, outcome_unknown_operation_ids=()
                ),
                message_id=MessageId(f"{label}-failed"),
                occurred_at=self.tick(),
                source=SOURCE,
            ),
        )

    async def read_wake(self, label: str, *, decided: bool = False) -> RunId:
        """An event wakes an execution, whose one Step reads and returns."""

        fired, _ = await self.fire(label)
        run_id, _ = await self.admit(label, fired)
        await self.start(label, run_id)
        await self.read_and_return(label, run_id, decided=decided)
        return run_id

    async def failing_wake(
        self, label: str, *, settings: ExecutionSettings | None = None
    ) -> RunId:
        """An event wakes an execution, which fails before it reads anything."""

        fired, _ = await self.fire(label)
        run_id, _ = await self.admit(label, fired, settings=settings)
        await self.start(label, run_id)
        await self.fail(label, run_id)
        return run_id


@asynccontextmanager
async def open_aging_context(
    root: Path, *, reopen: bool = False
) -> AsyncIterator[AgingContext]:
    """A running Context owner on a new store, or on the one `root` holds."""

    initial = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=CONTEXT_ID,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Personal",
                instructions="Personal",
                opened_message_id=MessageId("opened"),
            ),
        )
    )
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
    path = root / "domain.db"
    owner_id = ActorStateOwnerId(str(CONTEXT_ID))
    if reopen:
        log, materialization = await SQLiteMessageLog.open_with_state(
            path,
            definitions=definitions,
            scope=MessageScope.CONTEXT,
            owner_id=owner_id,
            validate_history=True,
        )
        initial = assemble_current_context_state(
            materialization or await log.read_current_state()
        )
    else:
        log = await SQLiteMessageLog.create_exclusive(
            path,
            definitions=definitions,
            scope=MessageScope.CONTEXT,
            owner_id=owner_id,
            initial_plan=plan_initial_context_state(initial),
        )

    async def read_configuration(digest: str) -> ResolvedContext:
        return read_stored_run_configuration(path, digest)

    faults: list[BaseException] = []
    actor = ContextActor(
        message_log=log,
        initial_state=initial,
        commands=commands,
        message_definitions=definitions,
        publication_loader=PinnedPluginMessageDefinitionPublicationLoader(
            ResourcePluginPackageReader(
                state_selector=select_context_resources,
                store=ContentAddressedResourceStore(root / "resources"),
                scope=ResourceScope.CONTEXT,
            ),
            frozenset(),
        ),
        publication_installer=installer,
        observer=_Observer(),
        on_fault=faults.append,
        mailbox_capacity=4,
        shutdown_timeout_seconds=30,
        read_run_configuration=read_configuration,
    )
    async with actor.running():
        yield AgingContext(
            actor=actor,
            definitions=definitions,
            clock=1 + len(initial.runs) * 10,
        )
    if faults:
        raise faults[0]


async def recover_aging_context(
    root: Path, definitions: EffectiveMessageDefinitionRegistry
) -> ContextState:
    """The Context state a restart reads back from the store at `root`."""

    reopened = await SQLiteMessageLog.open(
        root / "domain.db",
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(CONTEXT_ID)),
    )
    try:
        return assemble_context_state(await reopened.read_complete_state())
    finally:
        await reopened.close()
