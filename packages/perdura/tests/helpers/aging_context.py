"""Drive one Context's wakes through a real ContextActor on SQLite.

The commands are the ones the Host submits: a timer event fires, the wake it
causes is admitted as a native Inference, and the Inference either reads its
input and replies or fails before reading anything.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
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
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log.held_messages import read_held_message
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
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.actor import ContextActor
from perdura.kernel.context.code_run_definitions import (
    END_INFERENCE,
    EndInference,
    InferenceEnded,
)
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.commands import AdmitInference
from perdura.kernel.context.conversation import InferenceInvocation
from perdura.kernel.context.current_state import (
    assemble_context_state,
    assemble_current_context_state,
    plan_initial_context_state,
)
from perdura.kernel.context.definitions import (
    ADMIT_INFERENCE,
    context_command_definitions,
    context_message_definitions,
    select_context_resources,
)
from perdura.kernel.context.inference_admission import (
    TERMINATE_INFERENCE,
    TerminateInference,
)
from perdura.kernel.context.inference_prompt_record import (
    RECORD_INFERENCE_PROMPT,
    InferencePromptPurpose,
    InferencePromptRecorded,
    RecordInferencePrompt,
    prompt_revision,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.scheduling.models import SchedulePhase
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.visibility_catalog import (
    install_context_message_visibility,
)
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    CommittedMessageDefinitionInstaller,
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.resource.models import ResourceScope
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)
from returns.result import Result, Success

from helpers.context_definitions import fixture_delivery_policy, no_effective_skills
from helpers.context_execution import bind_responsible, read_responsible

CONTEXT_ID = ContextId("aging-personal")
# Every admitted Inference names a model, which its model requests must match.
_SETTINGS = ExecutionSettings(default_model_id="aging-model")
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
    ) -> tuple[OperationId, float]:
        inference_id = OperationId(f"{label}-wake")
        lineage = ContextLineage(nodes=(self.state.record,))
        elapsed = await self.ask(
            f"{label}-admit",
            ADMIT_INFERENCE,
            AdmitInference(
                invocation=InferenceInvocation(
                    context_id=CONTEXT_ID,
                    operation_id=inference_id,
                    wake_message_id=wake,
                ),
                lineage=lineage,
                configuration=resolve_context(lineage, defaults=settings or _SETTINGS),
                responsible=read_responsible(self.state),
                message_id=MessageId(f"{label}-admitted"),
                occurred_at=self.tick(),
                source=SOURCE,
            ),
        )
        return inference_id, elapsed

    async def record_prompt(self, label: str, inference_id: OperationId) -> None:
        """Commit what the Inference's first model request is about to send."""

        admission = self.state.code_runs.inference_admission(inference_id)
        assert admission is not None
        messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": f"user {label} " + "text " * 40},
        ]
        await self.ask(
            f"{label}-prompt",
            RECORD_INFERENCE_PROMPT,
            RecordInferencePrompt(
                message_id=MessageId(f"{label}-prompt-recorded"),
                occurred_at=self.tick(),
                source=SOURCE,
                request=InferencePromptRecorded(
                    context_id=CONTEXT_ID,
                    run_id=admission.origin.run_id,
                    purpose=InferencePromptPurpose.REPLY,
                    inference_id=inference_id,
                    model_id=admission.model_id,
                    requested_at=OccurredAt(self.clock),
                    revision=prompt_revision(messages, []),
                    messages=messages,
                    tools=[],
                ),
            ),
        )

    async def reply(self, label: str, inference_id: OperationId) -> None:
        """End the Inference with a turn that calls no tool."""

        admission = self.state.code_runs.inference_admission(inference_id)
        assert admission is not None
        await self.ask(
            f"{label}-reply",
            END_INFERENCE,
            EndInference(
                message_id=MessageId(f"{label}-replied"),
                occurred_at=self.tick(),
                source=SOURCE,
                ended=InferenceEnded(
                    context_id=CONTEXT_ID,
                    inference_id=inference_id,
                    goal_revision=self.state.code_runs.goal_revision.value,
                    inference_origin=admission.origin,
                    provider_completion=ModelCompletion(
                        content="Read.",
                        finish_reason="stop",
                        usage=UsageMetrics(),
                    ).model_dump(mode="json"),
                ),
            ),
        )

    async def fail(self, label: str, inference_id: OperationId) -> float:
        return await self.ask(
            f"{label}-fail",
            TERMINATE_INFERENCE,
            TerminateInference(
                context_id=CONTEXT_ID,
                inference_id=inference_id,
                phase=InferencePhase.FAILED,
                failure=RunFailure(
                    category=ErrorCategory.SANDBOX_FAILED,
                    developer=DeveloperDiagnostic(summary="wake failed"),
                    agent_sentence="This Agent did not complete.",
                    exit_code=1,
                ),
                message_id=MessageId(f"{label}-failed"),
                occurred_at=self.tick(),
                source=SOURCE,
            ),
        )

    async def read_wake(self, label: str, *, decided: bool = False) -> OperationId:
        """An event wakes an Inference, which reads it and replies."""

        fired, _ = await self.fire(label)
        inference_id, _ = await self.admit(label, fired)
        if decided:
            await self.record_prompt(label, inference_id)
        await self.reply(label, inference_id)
        return inference_id

    async def failing_wake(
        self, label: str, *, settings: ExecutionSettings | None = None
    ) -> OperationId:
        """An event wakes an Inference, which fails before it reads anything."""

        fired, _ = await self.fire(label)
        inference_id, _ = await self.admit(label, fired, settings=settings)
        await self.fail(label, inference_id)
        return inference_id


def _composed_definitions() -> tuple[
    EffectiveMessageDefinitionRegistry, CommittedMessageDefinitionInstaller
]:
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    install_context_message_visibility(
        registry=registry,
        additional_registrations=(),
    )
    registry.close()
    return compose_effective_message_definition_registry(registry)


def aging_definitions() -> EffectiveMessageDefinitionRegistry:
    """The Message definitions an aging Context's store is read with."""

    return _composed_definitions()[0]


def aging_record() -> ContextRecord:
    """The record of the aging Context, before its responsible Endpoint."""

    return ContextRecord(
        context_id=CONTEXT_ID,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Personal",
        instructions="Personal",
        opened_message_id=MessageId("opened"),
    )


@asynccontextmanager
async def open_aging_context(
    root: Path,
    *,
    reopen: bool = False,
    initial_state: ContextState | None = None,
    message_reads: list[MessageId] | None = None,
    history_idle_seconds: float | None = None,
) -> AsyncIterator[AgingContext]:
    """A running Context owner on a new store, or on the one `root` holds.

    A new store starts at `initial_state` when one is given. Each Message the
    owner reads from the store by identity is appended to `message_reads`.
    """

    initial = (
        bind_responsible(ContextState(record=aging_record()))
        if initial_state is None
        else initial_state
    )
    definitions, installer = _composed_definitions()
    commands = CommandDefinitionRegistry()
    for definition in context_command_definitions(
        ExecutionConfig(runtime_operation_timeout_seconds=5),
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

    async def read_message(
        message_id: MessageId,
    ) -> dict[int, PostedCommunicationMessage]:
        if message_reads is not None:
            message_reads.append(message_id)
        return read_held_message(path, owner_id=str(CONTEXT_ID), message_id=message_id)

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
        read_message=read_message,
        history_idle_seconds=history_idle_seconds,
    )
    async with actor.running():
        yield AgingContext(
            actor=actor,
            definitions=definitions,
            clock=1 + len(initial.code_runs.admissions) * 10,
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
