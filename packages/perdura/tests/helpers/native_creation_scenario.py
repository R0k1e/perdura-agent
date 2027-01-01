"""Actual actor/SQLite creation through the calls of a claimed native CodeRun."""

from contextlib import asynccontextmanager

from perdura.abi.context import ContextControlAction
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import ContextCaller, ContextCreateOptions
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import (
    MessageAuthority,
)
from perdura.app.context_agent_run_control import ContextAgentRunControl
from perdura.bootstrap.context_services import workspace_folder_policy
from perdura.infra.persistence.context.layout import (
    context_store_root,
)
from perdura.infra.runtime.context_agent_creation import ContextAgentCreation
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.infra.runtime.context_resources import ContextResourceServices
from perdura.infra.runtime.context_workspace import CurrentRunFilesystem
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.context.code_run_state import CodeRunClaim, InferenceAdmission
from perdura.kernel.messaging.command import Command
from perdura.kernel.syscall.commands import (
    RecordOperation,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.kernel.syscall.operation_rows import RECORD_OPERATION
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
)

from helpers.actor_deadline import actor_test_deadline
from helpers.context_view import view_context
from helpers.native_active_run import native_active_run


class NativeCreationScenario:
    """Calls the claimed CodeRun of an active Inference records; they name no Run."""

    def __init__(
        self,
        opened,
        root,
        context_id: ContextId,
        inference: InferenceAdmission,
        claim: CodeRunClaim,
    ):
        self.opened = opened
        self.root = root
        self.context_id = context_id
        self.inference = inference
        self.claim = claim
        self.run_id = None
        self.counter = 0
        self.coordinator = opened.coordinator
        self.access = LocalContextExecutionAccess(
            instance_root=root,
            contexts=opened.contexts,
            commands=opened.commands,
            configurations=opened.configurations,
            coordinator=self.coordinator,
            deadline=actor_test_deadline,
        )
        self.filesystems = CurrentRunFilesystem(
            contexts=opened.contexts,
            configurations=opened.configurations,
            coordinator=self.coordinator,
            directories=opened.contexts.directories,
        )
        self.resources = ContextResourceServices(
            root, opened.contexts, actor_test_deadline
        )
        self.admission = ContextAgentCreation(
            access=self.access,
            configurations=opened.configurations,
            provisioning=opened.provisioning,
            directory=lambda: opened.instance.state.contexts,
            folders=workspace_folder_policy(root),
            models=lambda: tuple(
                str(model.model_id) for model in opened.instance.state.settings.models
            ),
        )
        self.control = ContextAgentRunControl(
            access=self.access,
            coordinator=self.coordinator,
            clock=lambda: OccurredAt(10),
        )
        self.values = FilesystemPythonValueRepository(
            context_store_root(root, context_id)
        )

    async def record(self, name: str, arguments: JsonObject, *, operation_id=None):
        self.counter += 1
        operation_id = operation_id or OperationId(f"native-call:{self.counter}")
        caller = ContextCaller(
            context_id=self.context_id, run_id=self.run_id, operation_id=operation_id
        )
        await self.command(
            RECORD_OPERATION,
            RecordOperation(
                operation_id=operation_id,
                occurred_at=OccurredAt(9),
                request=RecordSyscallRequest(
                    host_handle_source_operation_id=None,
                    context_id=self.context_id,
                    run_id=None,
                    operation_id=operation_id,
                    origin=CodeRunOperationOrigin(claim_message_id=self.claim.claim_id),
                    request=SyscallRequest(
                        name=SyscallName(name),
                        result_authority=MessageAuthority.RUNTIME,
                        arguments=arguments,
                    ),
                    message_id=MessageId(f"{operation_id}:requested"),
                    occurred_at=OccurredAt(8),
                    deadline_at=OccurredAt(60),
                ),
                started=RecordSyscallExecutionStarted(
                    operation_id=operation_id,
                    message_id=MessageId(f"{operation_id}:executing"),
                    occurred_at=OccurredAt(9),
                ),
            ),
        )
        return caller

    async def command(self, name, data):
        return await self.opened.commands.submit(
            self.context_id,
            Command(command_id=CommandId(str(data.operation_id)), name=name, data=data),
            deadline=actor_test_deadline(),
        )

    def requested(self, **overrides):
        return ContextCreateOptions(instructions="Do the work", **overrides)

    async def invoke(self, requested):
        await self.projection()
        caller = await self.record(
            ContextHostOperation.CREATE.value, requested.model_dump(mode="json")
        )
        receipt = await self.create(caller, requested)
        target = await view_context(self.opened.contexts, receipt.context_id)
        return caller, receipt, target.record

    async def create(self, caller, requested):
        async with self.coordinator.hold():
            return await self.admission.create_from_code_held(
                await self.access.validate_call(
                    caller,
                    ContextHostOperation.CREATE,
                    requested.model_dump(mode="json"),
                ),
                requested,
                ContextHostOperation.CREATE,
                operation_id=caller.operation_id,
                folder=None,
                child_flags=None,
            )

    async def projection(self):
        execution = await self.opened.configurations.inference_execution(
            self.context_id, self.inference.origin.operation_id
        )
        configuration = execution.configuration
        async with self.coordinator.hold():
            projection = await self.filesystems.authorized_context_projection_held(
                configuration
            )
            self.filesystems.provision_context_directories_held(
                projection, configuration.workspace_id
            )
            return projection

    async def cancel(self, receipt):
        arguments: JsonObject = {"context_id": receipt.context_id}
        caller = await self.record(ContextHostOperation.CANCEL.value, arguments)
        return await self.control.control(
            caller,
            context_id=receipt.context_id,
            action=ContextControlAction.CANCEL,
        )


@asynccontextmanager
async def native_creation_scenario(tmp_path):
    async with native_active_run(tmp_path, builtin_plugins=("tool-context",)) as (
        opened,
        context_id,
        admission,
        claim,
    ):
        yield NativeCreationScenario(opened, tmp_path, context_id, admission, claim)
