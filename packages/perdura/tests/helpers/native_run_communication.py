"""Canonical command/reducer composition for native Run family boundary tests."""

from dataclasses import dataclass, field
from pathlib import Path

import anyio
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.message import Message
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    FilesystemRefusalAliases,
    PermissionDisclosureContext,
)
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.infra.runtime.execution.run_communication_operations import (
    RunCommunicationOperations,
)
from perdura.infra.runtime.execution.run_interaction_operations import (
    RunInteractionOperations,
)
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, PositionedMessage
from perdura.kernel.run.commands import RecordStepExit
from perdura.primitive.identities import (
    CommandId,
    InstanceId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    SchemaVersion,
)

from helpers.context_definitions import context_commands, historical_context_commands
from helpers.historical_step_commands import StartRun, StartStep
from helpers.long_context_history import long_context
from helpers.requester_approval import UnexpectedRequesterApprovalTargets


@dataclass
class _LogAdvance:
    """Wakes operation subscriptions when this Context log or state moves."""

    generation: int = 0
    _waiters: list[anyio.Event] = field(default_factory=list)

    def notify(self) -> None:
        self.generation += 1
        waiters = self._waiters
        self._waiters = []
        for event in waiters:
            event.set()

    async def wait(self, seen: int) -> int:
        if self.generation != seen:
            return self.generation
        event = anyio.Event()
        self._waiters.append(event)
        if self.generation != seen:
            event.set()
        await event.wait()
        return self.generation


@dataclass
class FamilyContext:
    state: ContextState
    commands: list[Command] = field(default_factory=list)
    messages: list[Message] = field(default_factory=list)
    advances: _LogAdvance = field(default_factory=_LogAdvance)
    operation_id: OperationId = field(
        default_factory=lambda: OperationId("family-operation")
    )
    user_timezone: str = "UTC"
    instance_id: InstanceId = field(default_factory=lambda: InstanceId("local"))

    @property
    def context_id(self):
        return self.state.record.context_id

    @property
    def run_id(self):
        return self.state.runs[-1].invocation.run_id

    @property
    def step_id(self):
        return self.state.steps[-1].step_id

    def snapshot(self):
        return self.state

    def clock(self):
        return OccurredAt(10000)

    def command_id(self, discriminator):
        return CommandId(f"{self.operation_id}:{discriminator}")

    async def submit(self, command: Command):
        command_definitions = (
            historical_context_commands
            if isinstance(command.data, (StartRun, StartStep, RecordStepExit))
            else context_commands
        )
        definitions = command_definitions(
            ExecutionConfig(runtime_operation_timeout_seconds=30)
        )
        definition = next(item for item in definitions if item.name == command.name)
        assert definition.authorizer(command.data, self.state)
        messages = definition.decision(command.data, self.state)
        reducers = {item.name: item.reducer for item in context_message_definitions()}
        for message in messages:
            reduced = reducers[message.meta.name](self.state, message)
            assert isinstance(reduced, ContextState)
            self.state = reduced
            self.messages.append(message)
        self.commands.append(command)
        self.advances.notify()
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(len(messages)),
            message_ids=tuple(message.meta.id for message in messages),
        )

    async def lineage(self, context_id):
        assert context_id == self.context_id
        settings = (
            self.state.runs[-1].configuration.settings if self.state.runs else None
        )
        sandbox = SandboxMode.WORKSPACE_WRITE
        approval = ApprovalPolicy.ON_REQUEST
        network = True
        if settings is not None:
            if settings.sandbox is not None:
                sandbox = settings.sandbox
            if settings.approval is not None:
                approval = settings.approval
            if settings.network is not None:
                network = settings.network
        return ContextLineage(
            nodes=(self.state.record,),
            sandbox=sandbox,
            approval=approval,
            network=network,
        )

    async def get_message(self, context_id, message_id) -> PositionedMessage | None:
        assert context_id == self.context_id
        return next(
            (
                (LogPosition(index + 1), SchemaVersion(1), message)
                for index, message in enumerate(self.messages)
                if message.meta.id == message_id
            ),
            None,
        )

    def resolve_lineage(self, lineage):
        return resolve_context(lineage)


class NoIMSessions:
    def bound_account_permission_identity(self, *, profile_id, owner):
        raise PermissionError("No exact provider account identity is admitted")

    def session_descriptor(self, *, platform, name, chat_id):
        raise PermissionError("No provider session is admitted")


class NoExternalInteraction:
    def require_interaction_supported(self, *, endpoint_id, interaction):
        raise PermissionError("No external provider is installed")


def families(tmp_path: Path):
    context = FamilyContext(
        long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    )
    context.state = context.state.model_copy(
        update={
            "record": context.state.record.model_copy(
                update={
                    "opened_message_id": MessageId("context-opened"),
                }
            )
        }
    )
    declarations = context.state.record.declarations
    settings = declarations.settings.model_copy(
        update={"sandbox": SandboxMode.WORKSPACE_WRITE}
    )
    record = context.state.record.model_copy(
        update={"declarations": declarations.model_copy(update={"settings": settings})}
    )
    context.state = context.state.model_copy(update={"record": record})
    context.state = context.state.with_execution(
        run_by_id(context.state, context.run_id).model_copy(
            update={"configuration": resolve_context(ContextLineage(nodes=(record,)))}
        )
    )
    projection = ContextFilesystemProjection(
        context_id=context.context_id,
        run_id=context.run_id,
        workdir=tmp_path,
        workspace_access=FileAccess.READ_WRITE,
        shared_root=tmp_path / "shared",
        user_root=tmp_path,
        workspace_namespace=FilesystemNamespace.HOST,
        user_namespace=FilesystemNamespace.HOST,
    )
    communication = RunCommunicationOperations(context, projection, (), NoIMSessions())
    interactions = RunInteractionOperations(
        context,
        communication,
        NoExternalInteraction(),
        ContextLivePermissions(context.context_id, context),
        UnexpectedRequesterApprovalTargets(),
    )
    return context, communication, interactions


@dataclass
class FamilyKernelContext:
    interactions: RunInteractionOperations
    instance_id: InstanceId = field(default_factory=lambda: InstanceId("local"))

    @property
    def context_id(self):
        return self.interactions.context.context_id

    @property
    def run_id(self):
        return self.interactions.context.run_id

    @property
    def im_operations(self):
        return self.interactions.communication.im_admission

    async def require_permissions(
        self,
        requirements,
        *,
        reason="Permission required for this effect",
        ownership=(),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display=None,
    ):
        await self.interactions.require_permissions(
            requirements,
            reason=reason,
            ownership=ownership,
            disclosure=disclosure,
            refusal_aliases=refusal_aliases,
        )


async def prepared_interaction(interactions, operation, arguments):
    context = FamilyKernelContext(interactions)
    prepared = await interactions.prepare(operation, arguments, context)
    await context.require_permissions(
        prepared.requirements,
        ownership=prepared.ownership,
        refusal_aliases=prepared.refusal_aliases,
    )
    return await prepared.invoke(context)
