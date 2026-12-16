"""Open the independent Context Python residency with the Host's sandbox policy."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from secrets import token_hex
from typing import Never

from anyio import CancelScope
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.entropy import EntropyRequest
from perdura.abi.execution.process_boundary import ProcessBoundaryKind
from perdura.abi.execution.syscall import (
    OperationOrigin,
    RecordedSyscallSuccess,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    RuntimeResourcePermissionObject,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.app.plugin_host.hooks import RuntimeHookRegistry
from perdura.bootstrap.context_python_execution import ContextPythonRuntimeFactory
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_media_inputs_root,
    context_runtime_artifacts_root,
    context_runtime_root,
    context_store_root,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_shared_blob_owners_root,
)
from perdura.infra.runtime.execution.code_run_sandbox import ResidentCodeRunExecutor
from perdura.infra.runtime.execution.process_environment_preparation import (
    capture_startup_task_dotenv,
)
from perdura.infra.runtime.execution.python_value_syscall import (
    PythonValueSandboxSyscallArgumentNormalizer,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    RecordedSandboxSyscallDispatcher,
    step_operation_origin,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.infra.runtime.sandbox.process import SandboxLaunchConfig, SandboxProcess
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)
from perdura.kernel.context.code_run_state import CodeRunSubmission
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import ContextId, OperationId, StepId


@dataclass(frozen=True)
class ContextCodeEffects:
    runtime: ContextPythonRuntimeFactory
    context_id: ContextId

    async def execute(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
        step_index: int | None = None,
    ) -> RecordedSyscallSuccess:
        del operation_id, origin, step_id, deadline, step_index
        if request.name != "entropy.bytes":
            raise PermissionError("This operation has no CodeRun authority")
        intent = EntropyRequest.model_validate(request.arguments)
        runtime = self.runtime
        async with runtime.coordinator.hold():
            state = await runtime.contexts.current(self.context_id)
            policy = await runtime.configurations.runtime_file_policy(state)
            requirement = PermissionRequirement(
                object=RuntimeResourcePermissionObject(
                    instance_id=policy.instance_id,
                    context_id=self.context_id,
                    resource_kind="entropy",
                    resource_identity=str(self.context_id),
                ),
                level=PermissionLevel.READ,
            )
            decision = policy.resolve((requirement,), ownership=(requirement,))
            if decision.denied:
                raise PermissionDeniedError(
                    decision.denied,
                    writable_roots_only=decision.writable_roots_only,
                    refusal=decision.refusal,
                )
            return RecordedSyscallSuccess(
                result=SyscallResult(value=intent.host_result())
            )

    async def build_context(self, **_operation: object) -> Never:
        raise PermissionError("CodeRun has no Step hook context")

    async def dispatch_unrecorded(
        self, request: SyscallRequest, **_operation: object
    ) -> Never:
        raise PermissionError(
            f"CodeRun effects require a committed operation: {request.name}"
        )


@dataclass(frozen=True)
class ContextCodeRuntimeFactory:
    runtime: ContextPythonRuntimeFactory
    conversations: ContextConversationDispatcher

    async def workspace_routes(
        self, personal_id: ContextId
    ) -> tuple[dict[str, str], ...]:
        entries = self.runtime.catalog.state.contexts.entries
        routes: list[dict[str, str]] = []
        for entry in entries:
            intent = entry.intent
            if (
                entry.phase is not ContextProvisioningPhase.READY
                or intent.parent_context_id != personal_id
                or intent.layer is not AgentRole.WORKSPACE
            ):
                continue
            try:
                metadata = await self.runtime.contexts.read_routing_metadata(
                    intent.context_id
                )
            except ContextRuntimeUnavailableError:
                continue
            if metadata.lifecycle is ContextLifecycle.OPEN:
                routes.append(
                    {"context_id": str(metadata.context_id), "goal": metadata.goal}
                )
        return tuple(routes)

    @asynccontextmanager
    async def __call__(
        self, first_submission: CodeRunSubmission, *, file_policy: CurrentFilePolicy
    ) -> AsyncIterator[ResidentCodeRunExecutor]:
        runtime = self.runtime
        owner = first_submission.context_id
        root = runtime.instance_root
        runtime_root = context_runtime_root(root, owner)
        artifacts = context_runtime_artifacts_root(root, owner)
        environment = context_environment_root(root, owner)
        media = context_media_inputs_root(root, owner)
        async with runtime.coordinator.hold():
            state = await runtime.contexts.current(owner)
            policy = await runtime.configurations.runtime_file_policy(state)
            if policy != file_policy:
                raise PermissionError(
                    "Context file authority changed before CodeRun startup"
                )
            configuration = await runtime.configurations.configuration_for_held(state)
            filesystem = runtime.authorities.filesystems.context_projection_held(
                configuration
            )
            runtime.authorities.filesystems.provision_context_directories_held(
                filesystem, configuration.workspace_id
            )
            boundary = resolve_boundary_for_mode(
                runtime.process_boundary, policy.lineage.sandbox
            )
            bwrap = (
                boundary.kind is ProcessBoundaryKind.BWRAP
                and not boundary.isolation_released
            )

            def profile(ipc_root: Path | None):
                return runtime.profile.compile_for_owner(
                    policy=policy,
                    configuration=configuration,
                    projection=filesystem,
                    runtime_root=runtime_root,
                    environment_root=environment,
                    media_inputs_root=media,
                    constructor_private_tmp=bwrap,
                    runtime_ipc_root=ipc_root,
                    isolation_released=boundary.isolation_released,
                    publication_only=False,
                    constructs_process_home=bwrap,
                )

            compiled = profile(None)
            dotenv = capture_startup_task_dotenv(
                policy=policy, filesystem=filesystem, storage_profile=compiled.profile
            )
            registry = runtime.configurations.runtime_for(configuration).registry
            for directory in (artifacts, media, runtime_root / "package-cache"):
                make_directories(directory)

        await runtime.environment.ensure(
            runtime_root=environment,
            shared_dir=filesystem.shared_root,
            context_id=owner,
        )
        process = SandboxProcess(
            SandboxLaunchConfig(
                task_dotenv=dotenv,
                environment_root=environment,
                runtime_artifacts_root=artifacts,
                media_inputs_root=media,
                workdir=filesystem.workdir,
                private_root=filesystem.shared_root,
                security_config=runtime.security,
                runtime_identity=f"code-{token_hex(16)}",
                zmq_hub=runtime.zmq,
                host_environment=runtime.host_environment,
                context_id=owner,
                run_id=None,
                handle_classes=registry.handle_classes,
                storage_available=runtime.storage_available,
                shared_blob_owners_root=instance_shared_blob_owners_root(root),
                python_runtime_source=runtime.environment.require_python_runtime_source,
                silence_timeout=runtime.security.sandbox_silence_timeout,
                high_water_mark=runtime.security.sandbox_zmq_hwm,
                sandbox_ctx_setter_spec={
                    "module": "perdura.abi.execution.current_context",
                    "callable": "set_sandbox_ctx",
                },
                timezone_name=configuration.settings.user_timezone,
                sandbox_profile=compiled.profile,
                process_boundary=boundary,
                process_registry=runtime.process_registry,
                process_home_registry=runtime.process_home_registry,
                filesystem_sources=compiled.sources,
                filesystem_views=runtime.authorities.filesystem_views,
                filesystem_ownership=compiled.ownership,
                filesystem_bindings=compiled.bindings,
                runtime_ipc_profile=profile,
            )
        )
        values = FilesystemPythonValueRepository(context_store_root(root, owner))
        process.bind_python_value_repository(values)
        process.set_syscall_handler(
            RecordedSandboxSyscallDispatcher(
                goal_grants=runtime.goal_grants,
                context_id=owner,
                run_id=None,
                access=runtime.contexts,
                executor=ContextCodeEffects(runtime, owner),
                argument_normalizer=PythonValueSandboxSyscallArgumentNormalizer(
                    repository=values, transfer_reader=process, clock=runtime.clock
                ),
                visible_tool_owner=lambda tool_name: registry.resolve_visible_tool_result_owner(
                    tool_name
                ),
                result_authority=registry.resolve_callable_result_authority,
                hook_registry=RuntimeHookRegistry(),
                clock=runtime.clock,
                origin_resolver=step_operation_origin,
                value_repository=values,
                workspace_handoff=self.conversations.handoff_from_code,
            )
        )
        try:
            await process.start()
            yield ResidentCodeRunExecutor(owner, process, values, runtime.clock)
        finally:
            with CancelScope(shield=True):
                await process.aclose()
