"""Admitted call authority for Context application mutations, without operator identity."""

from collections.abc import Callable
from pathlib import Path
from time import time

from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import (
    OperationPhase,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.plugin.channel import (
    ChannelOperation,
    ChannelSendIntent,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    require_context_control_access,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_execution_port import ContextExecutionCommands
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.runtime.context_call_questions import (
    EXECUTING,
    UNSETTLED,
    authorizing_call,
    finished_im_setup,
    im_setup_profile_name,
    live_call,
    live_im_setup,
)
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.effects.outcomes import (
    redact_syscall_request,
)
from perdura.infra.runtime.execution.long_text_spill import resolve_json_value
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.communication.interaction_commands import (
    ADMIT_PERMISSION_APPROVAL,
    AdmitPermissionApproval,
)
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.lifecycle_commands import ReopenContext
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.resolution import (
    BuiltContext,
    ContextLineage,
)
from perdura.kernel.context.work.publications import PublishedResult
from perdura.kernel.execution.python_value import PythonValueRepository
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.resource.context_rows import registered_resource
from perdura.kernel.syscall.commands import RecordOperation
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OperationId,
)


def require_recorded_call(
    recorded: SyscallRequest,
    name: SyscallName,
    arguments: JsonObject,
    *,
    repository: PythonValueRepository,
    secret_parameters: tuple[str, ...] = (),
) -> None:
    if recorded.name != name:
        raise ContextAccessDenied("Call does not match its recorded operation name")
    candidate = redact_syscall_request(
        SyscallRequest(
            name=name,
            result_authority=recorded.result_authority,
            tool_name=recorded.tool_name,
            invocation_key=recorded.invocation_key,
            arguments=arguments,
        ),
        secret_parameters,
    )
    if (
        resolve_json_value(recorded.arguments, repository=repository)
        != candidate.arguments
    ):
        raise ContextAccessDenied(
            "Call arguments do not match their canonical recording"
        )


class LocalContextExecutionAccess:
    def __init__(
        self,
        *,
        contexts: ContextSupervisor,
        commands: ContextExecutionCommands,
        configurations: ContextRuntimeQueries,
        coordinator: ContextAdmissionCoordinator,
        deadline: Callable[[], LocalDeadline],
        instance_root: Path,
    ) -> None:
        self._contexts = contexts
        self._commands = commands
        self._configurations = configurations
        self._coordinator = coordinator
        self._deadline = deadline
        self._instance_root = instance_root

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self._contexts.read(context_id, question)

    async def validate_call(
        self,
        caller: ContextCaller,
        operation: ContextHostOperation | ChannelOperation,
        arguments: JsonObject,
    ) -> ContextNow:
        return await self._validate_recorded_call(
            await self._live_call(caller, EXECUTING), caller, operation, arguments
        )

    async def validate_preparation(
        self,
        caller: ContextCaller,
        operation: ContextHostOperation | ChannelOperation,
        arguments: JsonObject,
    ) -> ContextNow:
        return await self._validate_recorded_call(
            await self._live_call(caller, UNSETTLED), caller, operation, arguments
        )

    async def _validate_recorded_call(
        self,
        call: tuple[ContextNow, NativeOperationRecord],
        caller: ContextCaller,
        operation: ContextHostOperation | ChannelOperation,
        arguments: JsonObject,
    ) -> ContextNow:
        state, recorded = call
        configuration = await self._configurations.prepared_resident(caller.context_id)
        registry = self._configurations.runtime_for(configuration).registry
        require_recorded_call(
            recorded.request,
            SyscallName(operation.value),
            arguments,
            repository=FilesystemPythonValueRepository(
                context_store_root(self._instance_root, caller.context_id)
            ),
            secret_parameters=registry.resolve_syscall_secret_parameters(
                operation.value
            ),
        )
        if isinstance(operation, ContextHostOperation):
            availability = registry.resolve_syscall_availability(operation.value)
            if availability is None and operation is ContextHostOperation.CAPABILITIES:
                # Only `me` calls it, and only for the caller's own Context.
                allowed = (
                    arguments.get("context_id", caller.context_id) == caller.context_id
                )
            else:
                allowed = availability is not None and availability.allows(
                    configuration.layer,
                    caller=caller.context_id,
                    arguments=arguments,
                )
            if not allowed:
                raise ContextAccessDenied(
                    "Context operation is not available to this caller and target"
                )
        return state

    async def validate_channel_send(
        self, caller: ContextCaller, intent: ChannelSendIntent
    ) -> ContextNow:
        # Serialization here compares the structural source recording only;
        # execution continues with the same frozen typed intent.
        return await self.validate_call(
            caller,
            ChannelOperation.SEND,
            intent.model_dump(mode="json", exclude_unset=True),
        )

    async def validate_channel_send_preparation(
        self, caller: ContextCaller, intent: ChannelSendIntent
    ) -> ContextNow:
        """Compare the recorded Channel send while its effect may not have begun."""

        return await self.validate_preparation(
            caller,
            ChannelOperation.SEND,
            intent.model_dump(mode="json", exclude_unset=True),
        )

    async def now(self, caller: ContextCaller) -> ContextNow:
        """Validate the canonical operation while the application holds admission.

        Provider commands use this. An operation that has not crossed the
        effect barrier is not executing, so this refuses it.
        """

        state, _operation = await self._live_call(caller, EXECUTING)
        return state

    async def preparation_state(self, caller: ContextCaller) -> ContextNow:
        """The active operation while its effect has not necessarily started.

        Preparation and permission checks run before the effect barrier.
        They may see ``REQUEST_COMMITTED``. Provider commands keep
        ``snapshot`` and still require ``EXECUTING``.
        """

        state, _operation = await self._live_call(caller, UNSETTLED)
        return state

    async def _live_call(
        self, caller: ContextCaller, phases: frozenset[OperationPhase]
    ) -> tuple[ContextNow, NativeOperationRecord]:
        self._coordinator.require_held()
        await self._configurations.require_context_access_held(caller.context_id)
        return await self._contexts.read(
            caller.context_id,
            lambda rows: (context_now(rows), live_call(rows, caller, phases)),
        )

    async def im_setup_continuation_state(
        self,
        context_id: ContextId,
        lifecycle_operation_id: OperationId,
        session_id: str,
        deadline_at: float,
    ) -> tuple[ContextNow, NativeOperationRecord, NativeOperationRecord]:
        """Prove one pending native IM setup may still finish its own effect."""

        self._coordinator.require_held()
        if time() > deadline_at:
            raise ContextAccessDenied("IM setup continuation phase deadline expired")
        await self._configurations.require_context_access_held(context_id)
        return await self._contexts.read(
            context_id,
            lambda rows: (
                context_now(rows),
                *live_im_setup(rows, context_id, lifecycle_operation_id, session_id),
            ),
        )

    async def read_im_setup_continuation_receipt(
        self,
        context_id: ContextId,
        lifecycle_operation_id: OperationId,
        session_id: str,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None:
        """Return only the receipt that atomically completed this lifecycle."""

        self._coordinator.require_held()
        lifecycle = await self._contexts.read(
            context_id,
            lambda rows: finished_im_setup(
                rows, context_id, lifecycle_operation_id, session_id
            ),
        )
        if lifecycle is None:
            return None
        receipt = await self._contexts.read_command_receipt(context_id, command_id)
        if (
            receipt is None
            or lifecycle.terminal_message_id not in receipt.receipt.message_ids
        ):
            raise ContextAccessDenied(
                "IM setup success has no matching configuration command receipt"
            )
        return receipt

    async def im_setup_continuation_replay_configuration(
        self,
        context_id: ContextId,
        lifecycle_operation_id: OperationId,
        session_id: str,
        command_id: CommandId,
    ) -> BuiltContext:
        """Read the original admitted configuration only for a proven replay."""
        self._coordinator.require_held()
        receipt = await self.read_im_setup_continuation_receipt(
            context_id, lifecycle_operation_id, session_id, command_id
        )
        if receipt is None:
            raise ContextAccessDenied(
                "IM setup replay has no committed lifecycle receipt"
            )
        # The replay reads the Context's configuration as it is now.
        return await self._configurations.prepared_resident(context_id)

    async def im_setup_continuation_replay_profile_name(
        self,
        context_id: ContextId,
        lifecycle_operation_id: OperationId,
        session_id: str,
        command_id: CommandId,
    ) -> str:
        """Select the replay target from the actual committed lifecycle."""
        self._coordinator.require_held()
        receipt = await self.read_im_setup_continuation_receipt(
            context_id, lifecycle_operation_id, session_id, command_id
        )
        if receipt is None:
            raise ContextAccessDenied(
                "IM setup replay has no committed lifecycle receipt"
            )
        lifecycle = await self._contexts.read(
            context_id,
            lambda rows: finished_im_setup(
                rows, context_id, lifecycle_operation_id, session_id
            ),
        )
        if lifecycle is None:
            raise ContextAccessDenied(
                "IM setup replay has no committed lifecycle receipt"
            )
        return im_setup_profile_name(lifecycle)

    async def submit_im_setup_continuation(
        self,
        context_id: ContextId,
        lifecycle_operation_id: OperationId,
        session_id: str,
        deadline_at: float,
        command: Command,
    ) -> AppendReceipt:
        """Submit only the canonical configuration command for a live lifecycle."""

        self._coordinator.require_held()
        await self.im_setup_continuation_state(
            context_id, lifecycle_operation_id, session_id, deadline_at
        )
        if (
            str(command.name) != "context.configure_plugin"
            or getattr(command.data, "lifecycle_operation_id", None)
            != lifecycle_operation_id
            or getattr(command.data, "lifecycle_session_id", None) != session_id
        ):
            raise ContextAccessDenied(
                "IM setup continuation may submit only its paired Plugin command"
            )
        return await self._commands.submit_held(
            context_id, command, deadline=self._deadline()
        )

    async def read_command_receipt(
        self, caller: ContextCaller, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        await self.now(caller)
        return await self._contexts.read_command_receipt(caller.context_id, command_id)

    async def target(
        self, caller: ContextCaller, target_context_id: ContextId, access: FileAccess
    ) -> ContextNow:
        source = await self.now(caller)
        return await self._target_from_source(source, caller, target_context_id, access)

    async def preparation_target(
        self, caller: ContextCaller, target_context_id: ContextId, access: FileAccess
    ) -> ContextNow:
        source = await self.preparation_state(caller)
        return await self._target_from_source(source, caller, target_context_id, access)

    async def _target_from_source(
        self,
        source: ContextNow,
        caller: ContextCaller,
        target_context_id: ContextId,
        access: FileAccess,
    ) -> ContextNow:
        target = (
            source
            if target_context_id == caller.context_id
            else await self._contexts.now(target_context_id)
        )
        lineage = await self._configurations.lineage_for_held(target)
        require_context_control_access(lineage, caller.context_id, access)
        if target is not source:
            # Its rows would still answer for an owner that can act no more.
            self._contexts.require_available(target_context_id)
        if access is FileAccess.READ_WRITE:
            await self._configurations.require_context_access_held(target_context_id)
        return target

    async def read_target_command_receipt(
        self, caller: ContextCaller, target_context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        await self.target(caller, target_context_id, FileAccess.READ_WRITE)
        return await self._contexts.read_command_receipt(target_context_id, command_id)

    async def lifecycle_target(
        self,
        caller: ContextCaller,
        root_context_id: ContextId,
        target_context_id: ContextId,
        *,
        preparation: bool = False,
    ) -> tuple[ContextNow, ContextLineage]:
        """A Context in a subtree the caller controls, read whatever its lifecycle.

        The caller's control grant is judged on the subtree root; the target is
        that root or one of its descendants. A reopen addresses a closed
        Context, and the kernel judges its ancestors from the lineage it carries.
        A ``preparation`` read is the one a message makes before its effect
        barrier to reopen a reclaimed workspace; it accepts the committed
        request as well as the executing operation.
        """
        if preparation:
            await self.preparation_state(caller)
        else:
            await self.now(caller)
        root = await self._contexts.now(root_context_id)
        require_context_control_access(
            await self._configurations.lineage_for_held(root),
            caller.context_id,
            FileAccess.READ_WRITE,
        )
        target = (
            root
            if target_context_id == root_context_id
            else await self._contexts.now(target_context_id)
        )
        lineage = await self._configurations.lineage_for_held(target)
        if root_context_id not in {node.context_id for node in lineage.nodes}:
            raise ContextAccessDenied("A lifecycle target lies within its root")
        return target, lineage

    async def read_lifecycle_command_receipt(
        self,
        caller: ContextCaller,
        root_context_id: ContextId,
        target_context_id: ContextId,
        command_id: CommandId,
        *,
        preparation: bool = False,
    ) -> CommandCommitReceipt | None:
        await self.lifecycle_target(
            caller, root_context_id, target_context_id, preparation=preparation
        )
        return await self._contexts.read_command_receipt(target_context_id, command_id)

    async def submit_reopen(
        self,
        caller: ContextCaller,
        root_context_id: ContextId,
        target_context_id: ContextId,
        command: Command,
        *,
        preparation: bool = False,
    ) -> AppendReceipt:
        if not isinstance(command.data, ReopenContext):
            raise ContextAccessDenied("A lifecycle target admits only its reopen")
        await self.lifecycle_target(
            caller, root_context_id, target_context_id, preparation=preparation
        )
        return await self._commands.submit_held(
            target_context_id, command, deadline=self._deadline()
        )

    async def result_attachment(
        self, caller: ContextCaller, version_id: MessageId
    ) -> ResourceAttachment:
        await self.preparation_state(caller)
        positioned = await self._contexts.get_message(caller.context_id, version_id)
        version = None if positioned is None else positioned[2].data
        if (
            not isinstance(version, PublishedResult)
            or version.ref.context_id != caller.context_id
        ):
            raise ValueError(f"Delivered file version is absent: {version_id}")
        resource = version.file.resource
        await self._contexts.read(
            caller.context_id,
            lambda rows: registered_resource(rows, resource.resource_id),
        )
        return ResourceAttachment(resource_id=resource.resource_id, name=resource.name)

    async def submit_target(
        self, caller: ContextCaller, target_context_id: ContextId, command: Command
    ) -> AppendReceipt:
        await self.target(caller, target_context_id, FileAccess.READ_WRITE)
        return await self._commands.submit_held(
            target_context_id, command, deadline=self._deadline()
        )

    async def submit(self, caller: ContextCaller, command: Command) -> AppendReceipt:
        if command.name == ADMIT_PERMISSION_APPROVAL or only_notes(command):
            # The card and its pre-effect note are not provider work. Effect
            # commands still require the operation to be EXECUTING.
            await self._require_authorization_source(
                caller, asks_for_a_decision=_asks_for_a_decision(command)
            )
        else:
            try:
                await self.now(caller)
            except ContextAccessDenied:
                # Before the effect barrier a preparation may only replay a
                # command whose receipt already exists; that writes nothing.
                if (
                    await self._contexts.read_command_receipt(
                        caller.context_id, command.command_id
                    )
                    is None
                ):
                    raise
                await self.preparation_state(caller)
        return await self._commands.submit_held(
            caller.context_id, command, deadline=self._deadline()
        )

    async def _require_authorization_source(
        self, caller: ContextCaller, *, asks_for_a_decision: bool
    ) -> None:
        """Admit one authorization command before the effect barrier.

        A command that asks for a decision needs a run that can be asked. A
        card that waits for nothing, which names a leaving refused under
        `never`, needs only its live operation, as the kernel's own check
        does; otherwise a run that cannot ask would read a refused card in
        place of its permission denial.
        """

        self._coordinator.require_held()
        await self._configurations.require_context_access_held(caller.context_id)
        await self._contexts.read(
            caller.context_id,
            lambda rows: authorizing_call(
                rows, caller, asks_for_a_decision=asks_for_a_decision
            ),
        )


def only_notes(command: Command) -> bool:
    """Whether this writes a call's wait or grant, and no other stage of it."""

    data = command.data
    return (
        isinstance(data, RecordOperation)
        and data.authorization is not None
        and data.request is data.queued is data.started is data.end is None
    )


def _asks_for_a_decision(command: Command) -> bool:
    data = command.data
    if not isinstance(data, AdmitPermissionApproval):
        return True
    content = data.post.message.content
    return not (
        isinstance(content, InteractionRequestContent)
        and isinstance(content.request, ApprovalRequest)
        and not content.request.waits_for_decision
    )
