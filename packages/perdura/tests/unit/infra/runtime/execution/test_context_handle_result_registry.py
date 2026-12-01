"""Host projections use classes loaded by the admitted Context runtime."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock

import pytest
from helpers.builtin_plugins import (
    register_standard_plugins,
)
from helpers.host_environment import real_host_execution_snapshot
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.long_context_history import long_context
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.sandbox_launch_environment import absent_task_dotenv
from helpers.sandbox_run_admission import NoTaskNetworkEffects
from helpers.shell_runtime import default_shell_runtime_services
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.python_value import HandleIdentityField, HandleResultRef
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationState,
    RecordedSyscallSuccess,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.handle_ready import (
    HandleReady,
    ShellInvocationIdentity,
    WebSearchIdentity,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.context_secrets import ConfiguredContextSecretResolvers
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.persistence.context.layout import context_filesystem_roots
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.context_package_materialization import ContextPluginRuntime
from perdura.infra.plugin.run_bound_capabilities import RunBoundCapabilities
from perdura.infra.runtime.execution.agent_projection_binding import (
    AgentProjectionResolverFactory,
)
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimes
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.infra.runtime.sandbox.blob_store import read_shm
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.infra.runtime.sandbox.process import SandboxLaunchConfig, SandboxProcess
from perdura.infra.runtime.sandbox.zmq_hub import ZMQHub
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.filesystem import build_context_filesystem_projection
from perdura.kernel.context.models import ContextDeclarations, ContextDefinitionPin
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution import handle_registry
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.python_value import (
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
    ReturnedHandleTransfer,
)
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.operation.handle_ready import (
    HANDLE_READY,
    HANDLE_READY_SCHEMA_VERSION,
)
from perdura.kernel.operation.handle_result_bindings import handle_result_bindings
from perdura.kernel.run.inbox_models import (
    RunInboxDelivery,
    RunInboxFrame,
    RunInboxState,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.web.driver import WebSearchHandle
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    PluginName,
    PluginVersion,
    RuntimeComponentId,
)


@pytest.mark.anyio
async def test_selected_shell_registry_projects_delivered_handle_results(
    monkeypatch: pytest.MonkeyPatch,
):
    catalog = PluginRegistry()
    register_standard_plugins(PluginContext(plugin_name="catalog", registry=catalog))
    package = next(
        p for p in catalog.list_plugin_packages() if p.manifest.name == "tool-shell"
    )
    binding = PluginBinding(
        name=PluginName(package.manifest.name),
        version=PluginVersion(package.manifest.version),
        content_digest=package.content_digest,
        binding_message_id=MessageId("bind-web"),
    )
    base = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    record = base.record.model_copy(
        update={"declarations": ContextDeclarations(plugin_bindings=(binding,))}
    )
    configuration = resolve_context(ContextLineage(nodes=(record,)))
    step = base.steps[0]
    run = base.run(step.run_id).model_copy(update={"configuration": configuration})
    committed = {"exit_code": 0, "stdout": "recorded output", "stderr": ""}
    operation = base.operations.operations[0].model_copy(
        update={
            "request": SyscallRequest(
                name=SyscallName("shell.spawn"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={"command": ["echo", "recorded output"]},
            ),
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.SUCCEEDED,
            "terminal_message_id": MessageId("settled-search"),
            "terminal_at": OccurredAt(100),
            "result": SyscallResult(value=committed),
        }
    )
    ready = HandleReady(
        operation_id=operation.operation_id,
        context_id=step.context_id,
        owner_run_id=step.run_id,
        identity=ShellInvocationIdentity(
            invocation_id="invocation",
            session_id="shell-session",
            command=("echo", "recorded output"),
        ),
        operation="shell.spawn",
        status=OperationOutcome.SUCCEEDED,
    )
    meta = MessageMeta(
        id=MessageId("ready-search"),
        name=HANDLE_READY,
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("reproduction"),
        ),
        at=OccurredAt(101),
    )
    frame = RunInboxFrame(
        message_id=meta.id,
        schema_version=HANDLE_READY_SCHEMA_VERSION,
        meta=meta,
        payload=ready.model_dump(mode="json"),
    )
    delivery = RunInboxDelivery(
        run_id=step.run_id,
        message_id=meta.id,
        position=LogPosition(100),
        phase=RunInboxDeliveryPhase.CONSUMED,
    )
    ready_step = step.model_copy(update={"inbox_message_ids": (meta.id,)})
    state = ContextState.model_validate(
        {
            **base.model_dump(mode="python"),
            "record": record,
            "definition_pins": (ContextDefinitionPin.from_binding(binding),),
            "runs": (run,),
            "operations": OperationState(operations=(operation,)),
            "steps": (ready_step,),
            "inbox": RunInboxState(frames=(frame,), deliveries=(delivery,)),
        }
    )

    class Access:
        async def current(self, context_id):
            return (await self.snapshot(context_id)).current_view()

        async def snapshot(self, context_id):
            if context_id != state.record.context_id:
                raise ValueError("foreign Context")
            return state

        def resident_state(self, context_id):
            if context_id != state.record.context_id:
                raise ValueError("foreign Context")
            return state

    def context_factory(
        key, *, registry, driver_registry, context_secret_resolver_factory
    ):
        return PluginContext(
            plugin_name="runtime",
            instance_key=key,
            registry=registry,
            driver_registry=driver_registry,
            context_secret_resolver_factory=context_secret_resolver_factory,
            egress=host_configured_egress,
            shell_runtime=default_shell_runtime_services(),
        )

    def exact_package(pin):
        found = catalog.plugin_package(pin.name, pin.version)
        if found is None or found.content_digest != pin.content_digest:
            raise ValueError("missing exact pin")
        return found

    with TemporaryDirectory(prefix="perdura-native-registry-red-") as root:
        backend = SecretOperationBackend(
            Path(root) / "operations.json",
            LocalSecretBackend(Path(root) / "secrets.json"),
        )
        async with ContextPluginRuntime(
            package_roots=plugin_package_root_store_for_tests(),
            registry=catalog,
            context_factory=context_factory,
            dispatcher_factory=VFSDispatcher,
            cleanup_timeout_seconds=5,
            resolve_package=exact_package,
            secret_resolvers=lambda c: ConfiguredContextSecretResolvers(c, backend),
        ) as materializer:
            configurations = ContextRuntimeQueries(
                Access(),
                coordinator=ContextAdmissionCoordinator(),
                defaults=ExecutionSettings(),
                materializer=materializer,
            )
            await configurations.prepare_configuration(run.configuration)
            selected = configurations.runtime_for(run.configuration).registry
            # This unit consumes its reply locally, so install the receiving
            # sandbox's selected registry in this process before decoding.
            monkeypatch.setattr(
                handle_registry, "HANDLE_CLASS_REGISTRY", selected.handle_classes
            )
            assert selected.handle_classes.declared_types() == (
                "ShellInvocationHandle",
                "ShellSessionHandle",
            )
            cls = selected.handle_classes.resolve("ShellInvocationHandle")
            assert cls.result_value(committed) == committed
            snapshot = selected.build_context_tool_docs_snapshot(run.configuration)
            assert any(
                h.handle_type == "ShellInvocationHandle" for h in snapshot.handle_specs
            )
            factory = AgentProjectionResolverFactory(
                process_boundary=SHARED_LOOPBACK_BOUNDARY,
                core_guides=lambda context_id: MessageGuideContributionRegistry(),
                configurations=configurations,
                capabilities=MagicMock(spec=RunBoundCapabilities),
                memory=MagicMock(spec=MemoryRuntimes),
                guide_owner_exclusion_factory=lambda r,
                guides: r.excluded_message_guide_owners,
                step_compute_seconds=60,
            )
            resolver = factory(run=run)
            filesystem = build_context_filesystem_projection(
                user_namespace=FilesystemNamespace.TASK,
                user_owner_context_id=step.context_id,
                context_id=step.context_id,
                run_id=step.run_id,
                roots=context_filesystem_roots(Path(root), step.context_id),
                user_root=(
                    context_filesystem_roots(Path(root), step.context_id)
                ).workspace,
            )
            projected = resolver.context(
                state=state,
                step=ready_step,
                filesystem=filesystem,
                settings=ExecutionSettings(),
            )
            assert projected.handle_results[0].delivered is not None
            other_record = record.model_copy(
                update={
                    "context_id": ContextId("other-context"),
                    "declarations": ContextDeclarations(),
                }
            )
            other_configuration = resolve_context(ContextLineage(nodes=(other_record,)))
            await configurations.prepare_configuration(other_configuration)
            other_classes = configurations.runtime_for(
                other_configuration
            ).registry.handle_classes
            with pytest.raises(KeyError, match="ShellInvocationHandle"):
                handle_result_bindings(state, ready_step, snapshot, other_classes)

            profile = SandboxProfile(profile_id="selected-shell")
            launch = SandboxLaunchConfig(
                network_admission=NoTaskNetworkEffects(),
                task_dotenv=absent_task_dotenv(
                    workdir=Path(root), private_root=Path(root) / "private"
                ),
                environment_root=Path(root) / "environment",
                runtime_artifacts_root=Path(root) / "artifacts",
                media_inputs_root=Path(root) / "media-inputs",
                workdir=Path(root),
                private_root=Path(root) / "private",
                security_config=SecurityConfig(),
                runtime_identity="selected-shell-result",
                zmq_hub=ZMQHub(),
                host_environment=real_host_execution_snapshot(),
                context_id=step.context_id,
                run_id=step.run_id,
                handle_classes=selected.handle_classes,
                process_boundary=SHARED_LOOPBACK_BOUNDARY,
                sandbox_profile=profile,
            )
            process = SandboxProcess(launch)
            reference = HandleResultRef(
                handle_type="ShellInvocationHandle",
                identity=(
                    HandleIdentityField(
                        name="operation_id", value=str(operation.operation_id)
                    ),
                    HandleIdentityField(
                        name="invocation_id", value="returned-invocation"
                    ),
                ),
            )
            nested = RecordedSyscallSuccess(
                result=SyscallResult(value=reference.model_dump(mode="json"))
            )
            request = SandboxSyscallRequest(
                operation_id=operation.operation_id,
                step_id=step.step_id,
                deadline_at=OccurredAt(200),
                name=SyscallName("operation.result.read"),
                arguments={},
            )
            reply = SandboxSyscallReply(
                operation_id=operation.operation_id,
                outcome=RecordedSyscallSuccess(
                    result=SyscallResult(value=nested.model_dump(mode="json"))
                ),
            )
            try:
                transferred = await process.project_syscall_reply(request, reply)
                assert isinstance(transferred.outcome, RecordedSyscallSuccess)
                transferred_nested = RecordedSyscallSuccess.model_validate(
                    transferred.outcome.result.value
                )
                transfer = transferred_nested.result.value
                assert isinstance(transfer, dict)
                uid = transfer["shared_memory_uid"]
                assert isinstance(uid, str)
                value = read_shm(uid, namespace=uid.rsplit(":", 2)[0].rsplit("_", 1)[0])
                assert isinstance(value, ReturnedHandleTransfer)
                assert value.reference == reference
                process.consume_projected_python_value(uid)
                unknown = reference.model_copy(update={"handle_type": "UnknownHandle"})
                with pytest.raises(KeyError, match="UnknownHandle"):
                    await process.project_syscall_reply(
                        request, _reference_reply(operation.operation_id, unknown)
                    )
                foreign_process = SandboxProcess(
                    replace(launch, handle_classes=other_classes)
                )
                try:
                    with pytest.raises(KeyError, match="ShellInvocationHandle"):
                        await foreign_process.project_syscall_reply(request, reply)
                finally:
                    await foreign_process.aclose()
                repository = FilesystemPythonValueRepository(Path(root) / "values")
                expected = {"preserved": [1, 2, 3]}
                python_reference = repository.write(
                    expected,
                    producer=PythonValueProducer(
                        kind=PythonValueProducerKind.CONTEXT,
                        producer_id=PythonValueProducerId(str(step.context_id)),
                    ),
                    slot=PythonValueSlot.CONTEXT_RETURN_VALUE,
                    created_at=OccurredAt(102),
                )
                process.bind_python_value_repository(repository)
                python_transferred = await process.project_syscall_reply(
                    request, _reference_reply(operation.operation_id, python_reference)
                )
                assert isinstance(python_transferred.outcome, RecordedSyscallSuccess)
                python_nested = RecordedSyscallSuccess.model_validate(
                    python_transferred.outcome.result.value
                )
                python_transfer = python_nested.result.value
                assert isinstance(python_transfer, dict)
                python_uid = python_transfer["shared_memory_uid"]
                assert isinstance(python_uid, str)
                assert (
                    read_shm(
                        python_uid,
                        namespace=python_uid.rsplit(":", 2)[0].rsplit("_", 1)[0],
                    )
                    == expected
                )
                process.consume_projected_python_value(python_uid)
            finally:
                await process.aclose()


def _reference_reply(operation_id, reference):
    return SandboxSyscallReply(
        operation_id=operation_id,
        outcome=RecordedSyscallSuccess(
            result=SyscallResult(
                value=RecordedSyscallSuccess(
                    result=SyscallResult(value=reference.model_dump(mode="json"))
                ).model_dump(mode="json")
            )
        ),
    )


@pytest.mark.parametrize("valid", [True, False])
def test_declared_result_capability_preserves_value_projection_and_invalid_refusal(
    valid,
):
    """A pure result projection does not activate or execute the Web provider."""
    base = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    step = base.steps[0]
    result = {"query": "query", "results": []} if valid else {"results": []}
    operation = base.operations.operations[0].model_copy(
        update={
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.SUCCEEDED,
            "terminal_message_id": MessageId("web-settled"),
            "terminal_at": OccurredAt(100),
            "result": SyscallResult(value=result),
        }
    )
    ready = HandleReady(
        operation_id=operation.operation_id,
        context_id=step.context_id,
        owner_run_id=step.run_id,
        identity=WebSearchIdentity(search_id="search", query="query"),
        operation="web.search",
        status=OperationOutcome.SUCCEEDED,
    )
    meta = MessageMeta(
        id=MessageId("web-ready"),
        name=HANDLE_READY,
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("projection-test"),
        ),
        at=OccurredAt(101),
    )
    frame = RunInboxFrame(
        message_id=meta.id,
        schema_version=HANDLE_READY_SCHEMA_VERSION,
        meta=meta,
        payload=ready.model_dump(mode="json"),
    )
    delivery = RunInboxDelivery(
        run_id=step.run_id,
        message_id=meta.id,
        position=LogPosition(100),
        phase=RunInboxDeliveryPhase.CONSUMED,
    )
    state = base.model_copy(
        update={
            "operations": OperationState(operations=(operation,)),
            "inbox": RunInboxState(frames=(frame,), deliveries=(delivery,)),
        }
    )
    classes = HandleClassRegistry()
    classes.register_class(WebSearchHandle)
    binding = handle_result_bindings(
        state, step.model_copy(update={"inbox_message_ids": (meta.id,)}), None, classes
    )[0]
    if valid:
        assert binding.delivered is not None
        assert binding.delivered.value == WebSearchHandle.result_gist(
            WebSearchHandle.result_value(result)
        )
    else:
        assert binding.delivered is None
