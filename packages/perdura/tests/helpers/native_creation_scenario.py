"""Actual actor/SQLite creation and authenticated native publication boundaries."""

from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import Mock

from perdura.abi.context import ContextControlAction
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextCreateAdmission,
    ContextHostOperation,
)
from perdura.abi.execution.filesystem_plan import ExecutionFilesystemPlan
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.syscall import (
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import (
    MessageAuthority,
)
from perdura.app.context_agent_run_control import ContextAgentRunControl
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.bootstrap.context_services import workspace_folder_policy
from perdura.infra.persistence.context.layout import (
    context_runtime_root,
    context_store_root,
)
from perdura.infra.runtime.context_agent_creation import ContextAgentCreation
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.infra.runtime.context_live_permissions import (
    HeldPermissionLineage,
    RunLivePermissions,
)
from perdura.infra.runtime.context_resources import ContextResourceServices
from perdura.infra.runtime.context_submission_files import (
    ContextSubmissionFileAccess,
    NativePublicationFileSource,
)
from perdura.infra.runtime.context_workspace import CurrentRunFilesystem
from perdura.infra.runtime.execution.live_step_context import (
    LiveStepKernelContextFactory,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    BoundVfsSyscallExecutor,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import NativeFilesystemViews
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.workspace import workspace_of
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.python_value import (
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.run.runtime_projection import run_rebind_authority
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_REQUEST,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.primitive.identities import (
    CommandId,
    MessageId,
    OccurredAt,
    OperationId,
)

from helpers.actor_deadline import actor_test_deadline
from helpers.native_active_run import native_active_run
from helpers.native_filesystem_views import acquired_native_filesystem_view
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.run_owned_operations import UnexpectedRunOwnedOperations
from helpers.watch_storage_profile import watch_storage_profile


class NativeCreationScenario:
    def __init__(self, opened, root, context_id, run_id, step_id):
        self.opened = opened
        self.root = root
        self.context_id = context_id
        self.run_id = run_id
        self.step_id = step_id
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
        self.views = NativeFilesystemViews()
        self.publication_source = NativePublicationFileSource(
            access=self.access,
            coordinator=self.coordinator,
            configurations=opened.configurations,
            filesystems=self.filesystems,
            views=self.views,
            clock=lambda: OccurredAt(10),
        )
        self.files = ContextSubmissionFileAccess(
            access=self.access,
            coordinator=self.coordinator,
            source=self.publication_source,
        )
        self.admission = ContextAgentCreation(
            access=self.access,
            configurations=opened.configurations,
            coordinator=self.coordinator,
            provisioning=opened.provisioning,
            directory=lambda: opened.instance.state.contexts,
            resources=self.resources,
            files=self.files,
            instance_root=root,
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
            RECORD_SYSCALL_REQUEST,
            RecordSyscallRequest(
                host_handle_source_operation_id=None,
                context_id=self.context_id,
                run_id=self.run_id,
                operation_id=operation_id,
                origin=StepOperationOrigin(step_id=self.step_id),
                request=SyscallRequest(
                    name=SyscallName(name),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments=arguments,
                ),
                message_id=MessageId(f"{operation_id}:requested"),
                occurred_at=OccurredAt(8),
                deadline_at=OccurredAt(60),
            ),
        )
        await self.command(
            RECORD_SYSCALL_EXECUTION_STARTED,
            RecordSyscallExecutionStarted(
                operation_id=operation_id,
                message_id=MessageId(f"{operation_id}:executing"),
                occurred_at=OccurredAt(9),
            ),
        )
        return caller

    async def command(self, name, data):
        return await self.opened.commands.submit(
            self.context_id,
            Command(command_id=CommandId(str(data.message_id)), name=name, data=data),
            deadline=actor_test_deadline(),
        )

    def requested(self, **overrides):
        self.counter += 1
        arguments = self.values.write(
            {"question": "retained"},
            producer=PythonValueProducer(
                kind=PythonValueProducerKind.OPERATION,
                producer_id=PythonValueProducerId(f"arguments:{self.counter}"),
            ),
            slot=PythonValueSlot.CONTEXT_ARGUMENTS,
            created_at=OccurredAt(7),
        )
        return ContextCreateAdmission(
            goal="Do the work",
            arguments_ref=arguments,
            return_contract_ref=None,
            **overrides,
        )

    async def invoke(self, requested):
        await self.projection()
        caller = await self.record(
            ContextHostOperation.CREATE.value, requested.model_dump(mode="json")
        )
        receipt = await self.admission(caller, requested, ContextHostOperation.CREATE)
        target = await self.opened.contexts.snapshot(receipt.context_id)
        return caller, receipt, target.record.goal_signature

    async def projection(self):
        state = await self.opened.contexts.snapshot(self.context_id)
        async with self.coordinator.hold():
            projection = await self.filesystems.projection_held(state.run(self.run_id))
            self.filesystems.provision_run_directories_held(state.run(self.run_id))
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
async def acquired_publication_view(
    *,
    root,
    context_id,
    run_id,
    contexts,
    configurations,
    coordinator,
    filesystems,
    views,
):
    state = await contexts.snapshot(context_id)
    async with coordinator.hold():
        projection = await filesystems.projection_held(state.run(run_id))
        filesystems.provision_run_directories_held(state.run(run_id))
    state = await contexts.snapshot(context_id)
    policy = await configurations.runtime_file_policy(state)
    run = state.run(run_id)

    @asynccontextmanager
    async def current_policy():
        async def selected():
            current = await contexts.snapshot(context_id)
            return await configurations.runtime_file_policy(current)

        if coordinator.held_by_current_task():
            yield await selected()
        else:
            async with coordinator.hold():
                yield await selected()

    def reject_process_launch(current: CurrentFilePolicy) -> ExecutionFilesystemPlan:
        raise AssertionError(
            "Native publication and watch fixtures cannot launch a process"
        )

    compiler = watch_storage_profile(root)

    def publication_profile(current: CurrentFilePolicy) -> SandboxProfile:
        # The real compiler decides what this Run may publish, as in production.
        return compiler.publication_profile(
            activation=RunActivation(
                **run_rebind_authority(state, run, file_policy=current).model_dump()
            ),
            projection=projection,
            runtime_root=context_runtime_root(root, context_id),
            environment_root=root / "environment",
            media_inputs_root=root / "media-inputs",
        )

    factory = LiveStepKernelContextFactory(
        context_id=context_id,
        workspace_context_id=workspace_of(
            (node.context_id, node.layer) for node in policy.lineage.nodes
        ),
        context_lineage=tuple(node.context_id for node in policy.lineage.nodes),
        run_id=run_id,
        workdir=projection.workdir,
        private_root=projection.shared_root,
        filesystem_projection=projection,
        filesystem_views=views,
        file_policy_resolver=current_policy,
        runtime_root=context_runtime_root(root, context_id),
        execution_profile_resolver=reject_process_launch,
        publication_profile_resolver=publication_profile,
        environment_root=root / "environment",
        media_inputs_root=root / "media-inputs",
        shared_dir=None,
        effective_sandbox_profile=SandboxProfile(profile_id="native-publication"),
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
        settings=run.configuration.settings,
        input_resource_ids=(),
        readonly_resource_roots=(),
        pending_signals=frozenset(),
        runtime_config_resolver=Mock(),
        memory_runtime_resolver=Mock(),
        run_owned_operation_builder=lambda **kwargs: UnexpectedRunOwnedOperations(),
        context_operations=Mock(),
        live_permissions=RunLivePermissions(
            run,
            ContextLivePermissions(
                context_id,
                HeldPermissionLineage(
                    contexts,
                    configurations,
                    coordinator,
                ),
            ),
            filesystems,
            coordinator,
        ),
        gateway_sessions=Mock(),
        email_connections=Mock(),
        email_operations=Mock(),
        im_operations=Mock(),
    )
    executor = BoundVfsSyscallExecutor(dispatcher=Mock(), context_factory=factory)
    async with acquired_native_filesystem_view(
        bindings=projection.source_bindings(policy.instance_id, resolve=Path.resolve),
        ownership=projection.ownership(policy.instance_id, resolve=Path.resolve),
        instance_id=policy.instance_id,
        context_id=context_id,
        run_id=run_id,
        views=views,
        execution_context_builder=executor,
    ):
        yield


@asynccontextmanager
async def native_creation_scenario(tmp_path):
    async with native_active_run(tmp_path, builtin_plugins=("tool-context",)) as (
        opened,
        context_id,
        run_id,
        step_id,
    ):
        scenario = NativeCreationScenario(opened, tmp_path, context_id, run_id, step_id)
        async with acquired_publication_view(
            root=tmp_path,
            context_id=context_id,
            run_id=run_id,
            contexts=opened.contexts,
            configurations=opened.configurations,
            coordinator=scenario.coordinator,
            filesystems=scenario.filesystems,
            views=scenario.views,
        ):
            yield scenario
