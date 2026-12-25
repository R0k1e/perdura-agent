"""Admitted Step authority for Context application mutations, without operator identity."""

from collections.abc import Callable
from pathlib import Path
from time import time

from perdura.abi.execution.context_operations import ContextCaller, ContextHostOperation
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, validate_json_object_projection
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
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.execution.long_text_spill import resolve_json_value
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    redact_syscall_request,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.communication.interaction_commands import (
    ADMIT_PERMISSION_APPROVAL,
    AdmitPermissionApproval,
)
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.lifecycle_commands import ReopenContext
from perdura.kernel.context.operation_source import (
    operation_source,
    validate_live_operation_permission_origin,
)
from perdura.kernel.context.resolution import (
    BuiltContext,
    ContextLineage,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.publications import PublishedResult
from perdura.kernel.execution.python_value import PythonValueRepository
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.kernel.syscall.commands import RECORD_SYSCALL_AUTHORIZATION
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


def _granted_pre_effect_continuation(
    state: ContextState, operation: OperationRecord
) -> bool:
    """Whether this call is the one continuation of a granted pre-effect wait."""

    authorization = operation.authorization
    if (
        authorization is None
        or authorization.state is not OperationAuthorizationState.GRANTED
    ):
        return False
    step_id = state.operations.origin_step_id(operation)
    if step_id is None:
        return False
    try:
        step = legacy_steps.step_by_id(state, step_id)
    except (LookupError, ValueError):
        return False
    return step.context_id == operation.context_id and step.run_id == operation.run_id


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

    async def validate_call(
        self,
        caller: ContextCaller,
        operation: ContextHostOperation | ChannelOperation,
        arguments: JsonObject,
    ) -> ContextState:
        return await self._validate_recorded_call(
            await self.snapshot(caller), caller, operation, arguments
        )

    async def validate_preparation(
        self,
        caller: ContextCaller,
        operation: ContextHostOperation | ChannelOperation,
        arguments: JsonObject,
    ) -> ContextState:
        return await self._validate_recorded_call(
            await self.preparation_state(caller), caller, operation, arguments
        )

    async def _validate_recorded_call(
        self,
        state: ContextState,
        caller: ContextCaller,
        operation: ContextHostOperation | ChannelOperation,
        arguments: JsonObject,
    ) -> ContextState:
        recorded = state.operations.get(caller.operation_id)
        if recorded is None:
            raise ContextAccessDenied("Context operation is absent")
        configuration = (
            await self._configurations.run_configuration(
                run_by_id(state, caller.run_id)
            )
            if caller.run_id is not None
            else self._configurations.resident_configuration(caller.context_id)
        )
        built = await self._configurations.prepare_configuration(configuration)
        registry = self._configurations.runtime_for(built).registry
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
    ) -> ContextState:
        # Serialization here compares the structural source recording only;
        # execution continues with the same frozen typed intent.
        return await self.validate_call(
            caller,
            ChannelOperation.SEND,
            intent.model_dump(mode="json", exclude_unset=True),
        )

    async def validate_channel_send_preparation(
        self, caller: ContextCaller, intent: ChannelSendIntent
    ) -> ContextState:
        """Compare the recorded Channel send while its effect may not have begun."""

        return await self.validate_preparation(
            caller,
            ChannelOperation.SEND,
            intent.model_dump(mode="json", exclude_unset=True),
        )

    async def snapshot(self, caller: ContextCaller) -> ContextState:
        """Validate the canonical operation while the application holds admission.

        Provider commands use this. An operation that has not crossed the
        effect barrier is not executing, so this refuses it.
        """

        return await self._live_operation(
            caller,
            phases=frozenset({OperationPhase.EXECUTING}),
            refusal="Context call operation is not executing",
        )

    async def preparation_state(self, caller: ContextCaller) -> ContextState:
        """The active operation while its effect has not necessarily started.

        Preparation and permission checks run before the effect barrier.
        They may see ``REQUEST_COMMITTED``. Provider commands keep
        ``snapshot`` and still require ``EXECUTING``.
        """

        return await self._live_operation(
            caller,
            phases=frozenset(
                {OperationPhase.REQUEST_COMMITTED, OperationPhase.EXECUTING}
            ),
            refusal="Context call operation is not live",
        )

    async def _live_operation(
        self,
        caller: ContextCaller,
        *,
        phases: frozenset[OperationPhase],
        refusal: str,
    ) -> ContextState:
        self._coordinator.require_held()
        state = await self._contexts.snapshot(caller.context_id)
        await self._configurations.require_context_access_held(caller.context_id)
        operation = state.operations.get(caller.operation_id)
        if (
            operation is None
            or operation.context_id != caller.context_id
            or operation.run_id != caller.run_id
        ):
            raise ContextAccessDenied(
                "Context call does not own its recorded operation"
            )
        if operation.phase not in phases:
            raise ContextAccessDenied(refusal)
        if caller.run_id is None:
            _require_live_source(state, operation, require_interactive=False)
            return state
        step_id = state.operations.origin_step_id(operation)
        active = legacy_steps.active_step(state, caller.run_id)
        owns_active_step = (
            step_id is not None and active is not None and active.step_id == step_id
        )
        # A granted pre-effect call finishes once after its Step has ended.
        # A later Step of the same Run is active then; the lost Step is not replayed.
        if not owns_active_step and not _granted_pre_effect_continuation(
            state, operation
        ):
            raise ContextAccessDenied("Context call does not own the active Step")
        if run_by_id(state, caller.run_id).phase not in {
            RunPhase.RUNNING,
            RunPhase.PAUSING,
        }:
            raise ContextAccessDenied("Context call Run is not executing")
        return state

    async def im_setup_continuation_state(
        self,
        context_id: ContextId,
        lifecycle_operation_id: OperationId,
        session_id: str,
        deadline_at: float,
    ) -> ContextState:
        """Prove one pending native IM setup may still finish its own effect."""

        self._coordinator.require_held()
        if time() > deadline_at:
            raise ContextAccessDenied("IM setup continuation phase deadline expired")
        state = await self._contexts.snapshot(context_id)
        if state.record.context_id != context_id:
            raise ContextAccessDenied("IM setup continuation crossed Context scope")
        await self._configurations.require_context_access_held(context_id)
        lifecycle = state.operations.get(lifecycle_operation_id)
        lifecycle_arguments = (
            None
            if lifecycle is None
            else _operation_arguments(
                lifecycle.request.arguments,
                location="IM setup lifecycle continuation",
            )
        )
        if (
            lifecycle is None
            or lifecycle.context_id != context_id
            or lifecycle.phase is not OperationPhase.EXECUTING
            or lifecycle.request.name != SyscallName("im.setup.lifecycle")
            or lifecycle_arguments is None
            or lifecycle_arguments.get("kind") != "im_setup_lifecycle"
            or lifecycle_arguments.get("session_id") != session_id
        ):
            raise ContextAccessDenied(
                "IM setup continuation requires its exact executing lifecycle"
            )
        source_identity = lifecycle_arguments.get("source_operation_id")
        source = (
            state.operations.get(OperationId(source_identity))
            if isinstance(source_identity, str)
            else None
        )
        source_arguments = (
            None
            if source is None
            else _operation_arguments(
                source.request.arguments,
                location="IM setup source operation",
            )
        )
        if (
            source is None
            or source.context_id != context_id
            or source.run_id != lifecycle.run_id
            or source.origin != lifecycle.origin
            or state.operations.origin_step_id(source)
            != state.operations.origin_step_id(lifecycle)
            or source.request.name
            not in {SyscallName("im.setup.begin"), SyscallName("im.setup.refresh")}
            or source.outcome not in {None, OperationOutcome.SUCCEEDED}
        ):
            raise ContextAccessDenied(
                "IM setup continuation does not match its source operation"
            )
        source_tool = source.request.tool_name or ""
        if (
            source_tool != lifecycle.request.tool_name
            or not source_tool.startswith("comms.")
            or not source_tool.endswith(
                ".setup.begin"
                if source.request.name == SyscallName("im.setup.begin")
                else ".setup.refresh"
            )
        ):
            raise ContextAccessDenied(
                "IM setup continuation does not match its provider Tool"
            )
        if source.request.name == SyscallName("im.setup.begin"):
            if source_arguments is None or source_arguments.get("scope") != "context":
                raise ContextAccessDenied(
                    "IM setup continuation cannot write outside its own Context"
                )
        elif (
            source_arguments is None or source_arguments.get("session_id") != session_id
        ):
            raise ContextAccessDenied(
                "IM setup refresh does not match its exact session"
            )
        if lifecycle.run_id is None:
            # Code started it: it goes on while its Context is open and goes
            # on with the same goal, after the code ended.
            _require_live_source(state, lifecycle, require_interactive=False)
            return state
        run = run_by_id(state, lifecycle.run_id)
        step_id = state.operations.origin_step_id(source)
        step = None if step_id is None else legacy_steps.find_step(state, step_id)
        if (
            run.phase not in {RunPhase.RUNNING, RunPhase.WAITING}
            or run.attempt is None
            or step is None
            or step.run_id != lifecycle.run_id
            or step.attempt != run.attempt
        ):
            raise ContextAccessDenied(
                "IM setup continuation is outside its live source Run attempt"
            )
        return state

    async def read_im_setup_continuation_receipt(
        self,
        context_id: ContextId,
        lifecycle_operation_id: OperationId,
        session_id: str,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None:
        """Return only the receipt that atomically completed this lifecycle."""

        self._coordinator.require_held()
        state = await self._contexts.snapshot(context_id)
        lifecycle = state.operations.get(lifecycle_operation_id)
        lifecycle_arguments = (
            None
            if lifecycle is None
            else _operation_arguments(
                lifecycle.request.arguments,
                location="IM setup lifecycle receipt",
            )
        )
        if (
            lifecycle is None
            or lifecycle.context_id != context_id
            or lifecycle.request.name != SyscallName("im.setup.lifecycle")
            or lifecycle_arguments is None
            or lifecycle_arguments.get("kind") != "im_setup_lifecycle"
            or lifecycle_arguments.get("session_id") != session_id
            or lifecycle.outcome is not OperationOutcome.SUCCEEDED
            or lifecycle.terminal_message_id is None
        ):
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
        state = await self._contexts.snapshot(context_id)
        lifecycle = state.operations.require(lifecycle_operation_id)
        if lifecycle.run_id is None:
            # Code reads the Context's configuration as it is now.
            return await self._configurations.prepared_resident(context_id)
        original = run_by_id(state, lifecycle.run_id)
        if original.invocation.context_id != context_id:
            raise ContextAccessDenied("IM setup replay Run belongs to another Context")
        return await self._configurations.prepare_configuration(
            (await self._configurations.run_with_configuration(original)).configuration
        )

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
        state = await self._contexts.snapshot(context_id)
        lifecycle = state.operations.require(lifecycle_operation_id)
        arguments = _operation_arguments(
            lifecycle.request.arguments, location="IM setup replay profile"
        )
        name = arguments.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ContextAccessDenied("IM setup replay has no canonical profile target")
        return name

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
        await self.snapshot(caller)
        return await self._contexts.read_command_receipt(caller.context_id, command_id)

    async def target(
        self, caller: ContextCaller, target_context_id: ContextId, access: FileAccess
    ) -> ContextState:
        source = await self.snapshot(caller)
        return await self._target_from_source(source, caller, target_context_id, access)

    async def preparation_target(
        self, caller: ContextCaller, target_context_id: ContextId, access: FileAccess
    ) -> ContextState:
        source = await self.preparation_state(caller)
        return await self._target_from_source(source, caller, target_context_id, access)

    async def _target_from_source(
        self,
        source: ContextState,
        caller: ContextCaller,
        target_context_id: ContextId,
        access: FileAccess,
    ) -> ContextState:
        target = (
            source
            if target_context_id == caller.context_id
            else await self._contexts.snapshot(target_context_id)
        )
        lineage = await self._configurations.lineage_for_held(target)
        require_context_control_access(lineage, caller.context_id, access)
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
    ) -> tuple[ContextState, ContextLineage]:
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
            await self.snapshot(caller)
        root = await self._contexts.snapshot(root_context_id)
        require_context_control_access(
            await self._configurations.lineage_for_held(root),
            caller.context_id,
            FileAccess.READ_WRITE,
        )
        target = (
            root
            if target_context_id == root_context_id
            else await self._contexts.snapshot(target_context_id)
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
        state = await self.preparation_state(caller)
        positioned = await self._contexts.get_message(caller.context_id, version_id)
        version = None if positioned is None else positioned[2].data
        if (
            not isinstance(version, PublishedResult)
            or version.ref.context_id != caller.context_id
        ):
            raise ValueError(f"Delivered file version is absent: {version_id}")
        resource = version.file.resource
        state.resources.require(resource.resource_id)
        return ResourceAttachment(resource_id=resource.resource_id, name=resource.name)

    async def submit_target(
        self, caller: ContextCaller, target_context_id: ContextId, command: Command
    ) -> AppendReceipt:
        await self.target(caller, target_context_id, FileAccess.READ_WRITE)
        return await self._commands.submit_held(
            target_context_id, command, deadline=self._deadline()
        )

    async def submit(self, caller: ContextCaller, command: Command) -> AppendReceipt:
        if command.name in {ADMIT_PERMISSION_APPROVAL, RECORD_SYSCALL_AUTHORIZATION}:
            # The card and its pre-effect note are not provider work. Effect
            # commands still require the operation to be EXECUTING.
            await self._require_authorization_source(
                caller, asks_for_a_decision=_asks_for_a_decision(command)
            )
        else:
            try:
                await self.snapshot(caller)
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
        state = await self._contexts.snapshot(caller.context_id)
        await self._configurations.require_context_access_held(caller.context_id)
        operation = state.operations.get(caller.operation_id)
        if (
            operation is None
            or operation.context_id != caller.context_id
            or operation.run_id != caller.run_id
            or operation.phase
            not in {OperationPhase.REQUEST_COMMITTED, OperationPhase.EXECUTING}
        ):
            raise ContextAccessDenied(
                "Authorization command requires its unsettled operation"
            )
        _require_live_source(state, operation, require_interactive=asks_for_a_decision)


def _require_live_source(
    state: ContextState, operation: OperationRecord, *, require_interactive: bool
) -> None:
    try:
        validate_live_operation_permission_origin(
            operation_source(
                state, operation, goal_epoch=state.record.permission_goal_epoch
            ),
            state,
            require_interactive=require_interactive,
        )
    except (ContextCommandRefused, LookupError, TypeError, ValueError) as error:
        raise ContextAccessDenied(
            "Authorization command has no live originating operation"
        ) from error


def _asks_for_a_decision(command: Command) -> bool:
    data = command.data
    if not isinstance(data, AdmitPermissionApproval):
        return True
    content = data.post.content
    return not (
        isinstance(content, InteractionRequestContent)
        and isinstance(content.request, ApprovalRequest)
        and not content.request.waits_for_decision
    )


def _operation_arguments(value: object, *, location: str) -> JsonObject:
    try:
        return validate_json_object_projection(value, location=location)
    except ValueError as error:
        raise ContextAccessDenied(
            f"{location} arguments are not a JSON object"
        ) from error
