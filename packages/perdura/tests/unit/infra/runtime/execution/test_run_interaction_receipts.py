"""An actual native Run interaction replays its SQLite receipt without a new card."""

from dataclasses import dataclass, replace

from helpers.context_definitions import context_commands
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from helpers.prepared_run_interaction import prepared_run_interaction
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageScope
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.actor.domain_command import ObserverPublishFailure
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.actor import ContextActor
from perdura.kernel.context.current_state import plan_initial_context_state
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    ValidatedMessageDefinitionPublication,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import LogPosition, OperationId
from pydantic import BaseModel
from returns.result import Result, Success


class NoPublications:
    async def load(
        self, message: Message, state: BaseModel
    ) -> ValidatedMessageDefinitionPublication:
        raise AssertionError("An interaction cannot publish definitions")


class Observer:
    def publish(
        self, through_position: LogPosition
    ) -> Result[None, ObserverPublishFailure]:
        return Success(None)


@dataclass
class ActorExecutionPorts:
    actor: ContextActor
    coordinator: ContextAdmissionCoordinator

    def resident_state(self, context_id):
        if context_id != self.actor.state.record.context_id:
            raise ValueError("Unknown Context")
        return self.actor.state

    async def lineage(self, context_id):
        self.coordinator.require_held()
        return ContextLineage(nodes=(self.resident_state(context_id).record,))

    async def snapshot(self, caller: ContextCaller):
        self.coordinator.require_held()
        return self.resident_state(caller.context_id)

    async def preparation_state(self, caller: ContextCaller):
        return await self.snapshot(caller)

    async def submit(self, caller: ContextCaller, command: Command):
        self.coordinator.require_held()
        return await self.actor.ref.ask(command, deadline=create_local_deadline(5))

    async def submit_held(self, context_id, command, *, deadline):
        self.coordinator.require_held()
        return await self.actor.ref.ask(command, deadline=deadline)

    async def get_message(self, context_id, message_id):
        raise AssertionError("This confirmation cannot read webhook binding facts")

    def subscribe(self, context_id):
        del context_id
        return _ClosedSubscription()


class _ClosedSubscription:
    async def receive(self) -> LogPosition:
        raise AssertionError("Confirmation creation cannot wait")

    async def aclose(self) -> None:
        return None


async def test_reconciled_interaction_replays_the_real_sqlite_receipt(tmp_path):
    boundary = NativeRunOperationBoundary(tmp_path)
    arguments = {
        "channel_id": operator_channel_id(boundary.state.record.context_id),
        "title": "Continue?",
        "body": "Release",
    }
    template = boundary.executor(
        InteractionOperation.REQUEST_CONFIRMATION.value,
        arguments,
        operation_id=OperationId("confirmation-operation"),
    )
    initial = boundary.state.model_copy(update={"log_position": LogPosition(0)})
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    registry.close()
    definitions, installer = compose_effective_message_definition_registry(registry)
    commands = CommandDefinitionRegistry()
    for definition in context_commands(
        ExecutionConfig(runtime_operation_timeout_seconds=5)
    ):
        commands.register(definition)
    commands.close()
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "interaction.db",
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(initial.record.context_id)),
        initial_plan=plan_initial_context_state(initial),
    )
    faults = []
    actor = ContextActor(
        message_log=log,
        initial_state=initial,
        commands=commands,
        message_definitions=definitions,
        publication_loader=NoPublications(),
        publication_installer=installer,
        observer=Observer(),
        on_fault=faults.append,
        mailbox_capacity=4,
        shutdown_timeout_seconds=5,
    )
    ports = ActorExecutionPorts(actor, boundary.coordinator)
    executor = replace(
        template,
        contexts=ports,
        access=ports,
        commands=ports,
        services=replace(
            template.services,
            live_permissions=ContextLivePermissions(initial.record.context_id, ports),
        ),
    )
    try:
        async with actor.running():
            first = await prepared_run_interaction(
                executor, InteractionOperation.REQUEST_CONFIRMATION, arguments
            )
            before = actor.state.log_position
            replayed = await prepared_run_interaction(
                executor, InteractionOperation.REQUEST_CONFIRMATION, arguments
            )
            assert first == replayed
            assert actor.state.log_position == before
            assert executor.committed_message_ids == (first["request_message_id"],)
            assert (
                len(actor.state.communication.all_messages())
                == len(initial.communication.all_messages()) + 1
            )
        assert faults == []
    finally:
        await log.close()
