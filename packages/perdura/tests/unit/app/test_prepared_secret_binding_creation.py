"""Prepared secret creation compares the actual binding before backend writes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.builtin_plugins import builtin_registry
from helpers.config_service import build_test_config_service
from helpers.context_plugin_services import _call, _harness, _Materializer, _Runtime
from helpers.live_code_run import CODE_CLAIM, CODE_RUN
from helpers.native_filesystem_views import HeldViewLookup
from helpers.native_run_communication import (
    NoExternalInteraction,
    NoIMSessions,
    families,
)
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.process_scratch import process_scratch_for_tests
from helpers.python_values import encoded_python_value
from helpers.requester_approval import UnexpectedRequesterApprovalTargets
from helpers.run_operation_services import file_watch_authority
from helpers.setup_service import FakeInstanceActorRef
from helpers.upgraded_history import upgraded_state
from perdura.abi.context_resources import (
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextHostOperation,
    ContextStoreSecretRequest,
)
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.filesystem_plan import ExecutionFilesystemPlan
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import IMProviderSpec, IMSetupField
from perdura.abi.plugin.host_ports import PreparedEffect
from perdura.abi.plugin.im_profile import IMPluginConfig
from perdura.abi.plugin.ownership import (
    IMProfileOwner,
    OwnerScopeKind,
    PluginBinding,
    PluginInstanceKey,
)
from perdura.abi.plugin.permission import (
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    PermissionUnavailableReason,
)
from perdura.abi.plugin.provider_search import WebSearchProvider
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.abi.plugin.security import (
    OpaqueSecretRef,
    SecretBindingMetadata,
    SecretLocalDecision,
    SecretNotBoundError,
)
from perdura.abi.tool.handle_ready import HandleOperationSubmission, WebSearchIdentity
from perdura.app.config.scoped_settings import (
    ScopedModelsSettingsPatch,
    ScopedSettingsPatch,
)
from perdura.app.context_agent_secrets import ContextAgentSecrets
from perdura.app.context_host_operations import (
    ContextHostOperations,
    PreparedContextSecretStore,
)
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_plugin_use_cases import ContextPluginUseCases
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.context_settings_use_cases import (
    ContextSecretDecisionRequest,
    ContextSettingsUseCases,
)
from perdura.app.messaging_credential_admission import (
    VerifiedMessagingProfile,
    messaging_credential_admissions,
)
from perdura.app.plugin.configuration import InstancePluginConfigCommands
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.config.models import ModelEntryPatch
from perdura.contracts.dashboard.context_permissions import (
    ContextPermissionsPatchRequest,
)
from perdura.contracts.dashboard.context_plugins import (
    ContextPluginBindingDecision,
    ContextPluginBindingRequest,
    ContextPluginConfigPatchRequest,
)
from perdura.contracts.dashboard.context_resources import (
    ContextResourceGrantsPatchRequest,
)
from perdura.infra.persistence.context.layout import (
    ContextDirectories,
    context_runtime_root,
)
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.plugin.validator import validate_plugin_declaration_shape
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.infra.runtime.execution.operation_executor import (
    RunOperationServices,
    RunOwnedOperationExecutor,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    redact_syscall_request,
)
from perdura.infra.runtime.inference.registry import selected_provider_model_metadata
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.context.code_run_definitions import (
    SETTLE_CODE_RUN,
    SettleCodeRun,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
    ContextInferenceOrigin,
    InferenceLifecycle,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.partitions.operation_history import CONTEXT_OPERATION
from perdura.kernel.context.plugin_commands import (
    BindContextPlugin,
    ConfigureContextPlugin,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings import instance_execution_settings_with_origin
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_CANCELLED,
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_REQUEST,
    RecordSyscallCancelled,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.plugins.builtin.im.config_provider import IMPluginConfigProvider
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OperationId,
    PluginName,
    PluginVersion,
    RuntimeComponentId,
    SecretName,
)
from perdura.primitive.setup_phase import SetupPhase
from pydantic import SecretStr
from returns.result import Success


class _AdmissionSubscription:
    """The executor subscribes, then closes when the effect is already inside."""

    async def receive(self) -> object:
        raise RuntimeError("Secret admission closed before a leaving was answered")

    async def aclose(self) -> None:
        return None


@dataclass
class NativePorts:
    runtime: _Runtime

    async def current(self, context_id):
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id):
        self.runtime.coordinator.require_held()
        return self.runtime.states[context_id]

    def resident_state(self, context_id):
        return self.runtime.states[context_id]

    async def read_command_receipt(self, context_id, command_id):
        self.runtime.coordinator.require_held()
        return self.runtime.receipts.get(command_id)

    async def submit_held(self, context_id, command: Command, *, deadline):
        self.runtime.coordinator.require_held()
        return await self.runtime.commit(context_id, command)

    async def get_message(self, context_id, message_id):
        return await self.runtime.get_message(context_id, message_id)

    def subscribe(self, context_id):
        return _AdmissionSubscription()

    async def lineage(self, context_id):
        self.runtime.coordinator.require_held()
        assert self.runtime.queries is not None
        return await self.runtime.queries.lineage_for_held(
            self.runtime.states[context_id]
        )


def _with_calling_code(
    state: ContextState, origin: ContextInferenceOrigin | None = None
) -> ContextState:
    """The Context while its code runs, submitted by the Inference of `origin`."""

    context_id = state.record.context_id
    goal = state.code_runs.goal_revision.value
    return state.model_copy(
        update={
            "code_runs": state.code_runs.model_copy(
                update={
                    "pending": (
                        CodeRunSubmission(
                            code_run_id=CODE_RUN,
                            context_id=context_id,
                            canonical_code="pass",
                            inputs=CodeRuntimePreparation(
                                args=encoded_python_value({})
                            ),
                            goal_revision=goal,
                            inference_origin=origin,
                        ),
                    ),
                    "running": (
                        CodeRunClaim(
                            code_run_id=CODE_RUN,
                            context_id=context_id,
                            claim_id=CODE_CLAIM,
                            goal_revision=goal,
                        ),
                    ),
                }
            )
        }
    )


def _working(state: ContextState) -> ContextState:
    """The Context whose open Inference submitted the code that runs."""

    state = upgraded_state(state)
    admission = state.code_runs.admissions[-1]
    admission = admission.model_copy(
        update={
            "origin": admission.origin.model_copy(update={"run_id": None}),
            "lifecycle": InferenceLifecycle(),
        }
    )
    state = state.model_copy(
        update={
            "code_runs": state.code_runs.model_copy(update={"admissions": (admission,)})
        }
    )
    return _with_calling_code(state, admission.origin)


ProfileSetup = Callable[
    [
        ContextPluginUseCases,
        _Runtime,
        _Materializer,
        ContextSettingsUseCases,
        ContextId,
        SettingsUseCases,
    ],
    Awaitable[None],
]


@asynccontextmanager
async def _fixture(
    root: Path,
    *,
    foreign=False,
    profile_setup: ProfileSetup | None = None,
    instance_defaults=False,
    parent_context_id: ContextId | None = None,
):
    with pytest.MonkeyPatch.context() as patch:
        _plugins, runtime, backend, materializer = _harness(root)
        registry = builtin_registry()
        if profile_setup is not None:
            for package in materializer.registry.list_plugin_packages():
                registry.record_plugin_package(package)
        materializer.registry = registry
        materializer.view = replace(materializer.view, registry=registry)
        if instance_defaults:
            assert runtime.queries is not None
            runtime.queries = ContextRuntimeQueries(
                NativePorts(runtime),
                coordinator=runtime.coordinator,
                defaults=lambda: instance_execution_settings_with_origin(
                    runtime.state.settings,
                    plugin_configurations=runtime.state.plugins.configurations,
                ),
                materializer=materializer,
            )
        family, communication, _ = families(root)
        if parent_context_id is not None:
            child = family.state.record.model_copy(
                update={"parent_context_id": parent_context_id}
            )
            family.state = family.state.model_copy(update={"record": child})
        runtime.states[family.context_id] = _working(family.state)
        caller = ContextCaller(
            context_id=family.context_id,
            run_id=None,
            operation_id=OperationId("native-store-source"),
        )
        target = ContextId("parent") if foreign else caller.context_id
        request = ContextStoreSecretRequest(
            context_id=target, name=SecretName("api"), secret_value="caller-value"
        )
        recorded = redact_syscall_request(
            SyscallRequest(
                name=SyscallName(ContextHostOperation.STORE_SECRET.value),
                result_authority=MessageAuthority.RUNTIME,
                arguments=request.model_dump(mode="json"),
            ),
            registry.resolve_syscall_secret_parameters(
                ContextHostOperation.STORE_SECRET.value
            ),
        )
        source = NativeOperationRecord(
            operation_id=caller.operation_id,
            context_id=caller.context_id,
            run_id=caller.run_id,
            origin=CodeRunOperationOrigin(claim_message_id=CODE_CLAIM),
            host_handle_source_operation_id=None,
            request=recorded,
            request_message_id=MessageId("native-store-request"),
            requested_at=family.clock(),
            deadline_at=None,
            phase=OperationPhase.EXECUTING,
        )
        state = runtime.states[caller.context_id]
        runtime.states[caller.context_id] = state.model_copy(
            update={
                "operations": state.operations.model_copy(
                    update={"operations": (*state.operations.operations, source)}
                )
            }
        )
        config = build_test_config_service(
            root,
            secret_backend=backend,
            instance_state=lambda: runtime.state,
            plugin_registry=registry,
        )
        settings = SettingsUseCases(backend, config)
        operator = ContextSettingsUseCases(runtime, config, settings=settings)
        ports = NativePorts(runtime)
        supervisor = MagicMock(spec=ContextSupervisor)
        supervisor.snapshot = AsyncMock(side_effect=ports.snapshot)
        supervisor.read_command_receipt = AsyncMock(
            side_effect=ports.read_command_receipt
        )
        access = LocalContextExecutionAccess(
            contexts=supervisor,
            commands=ports,
            configurations=runtime.queries,
            coordinator=runtime.coordinator,
            deadline=actor_test_deadline,
            instance_root=root,
        )
        secrets = ContextAgentSecrets(
            access=access,
            configurations=runtime.queries,
            coordinator=runtime.coordinator,
            settings=settings,
            clock=runtime.command_time,
        )
        host = ContextHostOperations(
            workspaces=MagicMock(),
            instance=MagicMock(),
            deliveries=MagicMock(),
            access=access,
            coordinator=runtime.coordinator,
            secrets=secrets,
            runs=MagicMock(),
            reads=MagicMock(),
            settings=MagicMock(),
            plugins=MagicMock(),
            capabilities=MagicMock(),
            run_control=MagicMock(),
            lifecycle=MagicMock(),
            messages=MagicMock(),
        )
        live = ContextLivePermissions(caller.context_id, ports)
        profile = SandboxProfile(profile_id="native-secret-store")
        assert runtime.queries is not None
        services = RunOperationServices(
            requester_targets=UnexpectedRequesterApprovalTargets(),
            context_messages=MagicMock(),
            filesystem_projection=communication.filesystem_projection,
            file_sources=file_watch_authority(
                contexts=ports,
                configurations=runtime.queries,
                coordinator=runtime.coordinator,
                directories=ContextDirectories(
                    instance_root=root, directory=lambda: runtime.state.contexts
                ),
                instance=lambda: runtime.state,
            ),
            plugin_agent=MagicMock(),
            resources=MagicMock(),
            submission_files=MagicMock(),
            interaction_support=NoExternalInteraction(),
            live_permissions=live,
            im_admission=NoIMSessions(),
            instance_state=lambda: runtime.state,
            settings=settings,
            public_base_url="",
            endpoint_limit=8,
            deliveries_per_minute=60,
            sandbox_profile=profile,
            configurations=runtime.queries,
        )
        operations = RunOwnedOperationExecutor(
            contexts=ports,
            access=access,
            commands=ports,
            coordinator=runtime.coordinator,
            context_id=caller.context_id,
            origin_run_id=None,
            origin_step_id=None,
            operation_id=caller.operation_id,
            operation_origin=source.origin,
            instance_root=root,
            clock=runtime.command_time,
            deadline_factory=actor_test_deadline,
            user_timezone="UTC",
            secret_backend=backend,
            services=services,
        )
        assert runtime.queries is not None
        queries = runtime.queries

        @asynccontextmanager
        async def current_file_policy() -> AsyncIterator[CurrentFilePolicy]:
            async with runtime.coordinator.hold():
                current = await ports.snapshot(caller.context_id)
                yield await queries.runtime_file_policy(current)

        def reject_execution_profile(
            policy: CurrentFilePolicy,
        ) -> ExecutionFilesystemPlan:
            raise AssertionError("Secret admission tests cannot launch a process")

        ctx = LiveStepKernelContext(
            context_id=caller.context_id,
            workspace_context_id=None,
            context_lineage=(caller.context_id,),
            run_id=caller.run_id,
            step_id=None,
            operation_id=caller.operation_id,
            operation_origin=source.origin,
            request=recorded,
            workdir=root,
            private_root=root / "private",
            filesystem_projection=communication.filesystem_projection,
            filesystem_views=HeldViewLookup(),
            file_policy_resolver=current_file_policy,
            execution_profile_resolver=reject_execution_profile,
            runtime_root=context_runtime_root(root, caller.context_id),
            environment_root=root / "environment",
            media_inputs_root=root / "media",
            shared_dir=root / "shared",
            settings=queries.resident_configuration(caller.context_id).settings,
            effective_sandbox_profile=profile,
            process_boundary=SHARED_LOOPBACK_BOUNDARY,
            pending_signals=frozenset(),
            runtime_config_resolver=MagicMock(),
            memory_runtime_resolver=MagicMock(),
            run_owned_operations=operations,
            context_operations=host,
            live_permissions=live,
            gateway_sessions=MagicMock(),
            email_connections=MagicMock(),
            email_operations=MagicMock(),
            im_operations=MagicMock(),
            deadline=actor_test_deadline(),
        )
        writes, reads, batches = [], [], []
        actual_set, actual_resolve, actual_prepare = (
            backend.set,
            backend.resolve,
            settings.prepare_context_secret_batch,
        )

        def record_set(command_id, binding, value):
            writes.append(binding)
            return actual_set(command_id, binding, value)

        def record_resolve(binding, revision):
            reads.append(binding)
            return actual_resolve(binding, revision)

        async def record_prepare(*, context_id, command_id, fields, binding_identities):
            batches.append(command_id)
            return await actual_prepare(
                context_id=context_id,
                command_id=command_id,
                fields=fields,
                binding_identities=binding_identities,
            )

        patch.setattr(backend, "set", record_set)
        patch.setattr(backend, "resolve", record_resolve)
        patch.setattr(settings, "prepare_context_secret_batch", record_prepare)
        if profile_setup is not None:
            plugins = PluginUseCases(
                registry,
                config,
                settings,
                MagicMock(),
                MagicMock(),
                CanonicalPluginArchiveAdapter(
                    process_scratch_for_tests(),
                    validate_declarations=validate_plugin_declaration_shape,
                ),
                MagicMock(),
                lambda manifest, available: (),
            )
            assert runtime.queries is not None
            _plugins = ContextPluginUseCases(
                runtime,
                configurations=runtime.queries,
                plugins=plugins,
                settings=settings,
                config=config,
                secret_backend=backend,
                agent_access=access,
            )
            await profile_setup(
                _plugins, runtime, materializer, operator, caller.context_id, settings
            )
        yield (
            runtime,
            backend,
            operator,
            host,
            ctx,
            caller,
            request,
            writes,
            reads,
            batches,
            access,
        )


async def _operator_store(runtime, operator, target, key, value, *, name="api"):
    result = await operator.decide_secret(
        _call(key),
        target,
        SecretName(name),
        ContextSecretDecisionRequest(
            expected_revision=runtime.states[target].record.revision,
            decision=SecretLocalDecision.BIND,
            value=SecretStr(value),
        ),
    )
    assert isinstance(result, Success), result


async def _prepare(host, ctx, caller, request):
    prepared = await host.prepare(ContextHostOperation.STORE_SECRET, request, ctx=ctx)
    assert isinstance(prepared, PreparedEffect)
    assert isinstance(prepared.provider_input, PreparedContextSecretStore)
    return prepared


async def _creation(root: Path, race: bool):
    async with _fixture(root) as (
        runtime,
        backend,
        operator,
        host,
        ctx,
        caller,
        request,
        writes,
        reads,
        batches,
        _access,
    ):
        prepared = await _prepare(host, ctx, caller, request)
        assert writes == reads == batches == []
        await ctx.require_permissions(
            prepared.requirements, ownership=prepared.ownership
        )
        if race:
            await _operator_store(
                runtime,
                operator,
                caller.context_id,
                "racing-operator-create",
                "occupant-value",
            )
            before = (len(writes), len(reads), len(batches))
            with pytest.raises(PermissionError):
                await prepared.invoke(ctx)
            assert (len(writes), len(reads), len(batches)) == before
            current = next(
                item
                for item in runtime.states[
                    caller.context_id
                ].record.declarations.secret_bindings
                if item.name == "api"
            )
            assert (
                current.binding_identity
                != prepared.provider_input.binding.binding_identity
            )

            key = SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.CONTEXT,
                owner_id=str(caller.context_id),
                name="api",
            )
            assert backend.resolve(key, current.revision) == "occupant-value"
        else:
            assert await prepared.invoke(ctx) == OpaqueSecretRef(name="api").model_dump(
                mode="json"
            )
            current = next(
                item
                for item in runtime.states[
                    caller.context_id
                ].record.declarations.secret_bindings
                if item.name == "api"
            )
            assert (
                current.binding_identity
                == prepared.provider_input.binding.binding_identity
            )
            assert len(writes) == len(batches) == 1

            repeated = await _prepare(host, ctx, caller, request)
            assert await repeated.invoke(ctx) == OpaqueSecretRef(name="api").model_dump(
                mode="json"
            )
            await _operator_store(
                runtime, operator, caller.context_id, "rotate-created", "rotated-value"
            )
            superseded = await _prepare(host, ctx, caller, request)
            with pytest.raises(PermissionError):
                await superseded.invoke(ctx)
            (rotated,) = runtime.states[
                caller.context_id
            ].record.declarations.secret_bindings
            key = SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.CONTEXT,
                owner_id=str(caller.context_id),
                name="api",
            )
            assert backend.resolve(key, rotated.revision) == "rotated-value"
            assert backend.resolve(key, current.revision) is None


async def _denied(root: Path, level: PermissionLevel | None, new: bool):
    async with _fixture(root) as (
        runtime,
        _backend,
        operator,
        host,
        ctx,
        caller,
        request,
        writes,
        reads,
        batches,
        _access,
    ):
        if not new:
            await _operator_store(
                runtime, operator, caller.context_id, "seed-existing", "existing-value"
            )
        prepared = await _prepare(host, ctx, caller, request)
        if level is not None:
            secret = prepared.provider_input.binding

            permission = ObjectPermissionRuleDraft(
                object=secret_binding_object(ctx.instance_id, secret),
                level=level,
                lifetime=PermissionRuleLifetime.CONTINUING,
            )
            result = await operator.patch_permissions(
                _call("deny-binding"),
                caller.context_id,
                ContextPermissionsPatchRequest(
                    expected_revision=runtime.states[caller.context_id].record.revision,
                    permissions=PermissionRulesDraft(rules=(permission,)),
                ),
            )
            assert isinstance(result, Success), result
        before = (len(writes), len(reads), len(batches))
        assert await prepared.invoke(ctx) == OpaqueSecretRef(name="api").model_dump(
            mode="json"
        )
        assert len(writes) == before[0] + 1


async def _foreign(root: Path):
    async with _fixture(root, foreign=True) as (
        runtime,
        _backend,
        operator,
        host,
        ctx,
        caller,
        request,
        writes,
        reads,
        batches,
        access,
    ):
        target = request.context_id
        result = await operator.patch_resource_grants(
            _call("grant-foreign-control"),
            target,
            ContextResourceGrantsPatchRequest(
                expected_revision=runtime.states[target].record.revision,
                resource_grants=(
                    ContextResourceGrant(
                        resource=SharedContextResource.CONTEXT,
                        audience=ResourceAudience.CONTEXT,
                        grantee_context_id=caller.context_id,
                        export_id=None,
                        access=FileAccess.READ_WRITE,
                    ),
                ),
            ),
        )
        assert isinstance(result, Success), result
        async with runtime.coordinator.hold():
            await access.target(caller, target, FileAccess.READ_WRITE)
        with pytest.raises(PermissionError):
            await _prepare(host, ctx, caller, request)
        assert writes == reads == batches == []


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("race", (False, True))
async def test_prepared_creation_commits_same_id_or_refuses_actual_racing_creator(
    tmp_path, race
):
    await _creation(tmp_path, race)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("level", "new"),
    ((None, False), (PermissionLevel.NONE, False), (PermissionLevel.NONE, True)),
)
async def test_missing_or_none_binding_write_cannot_reach_backend(tmp_path, level, new):
    await _denied(tmp_path, level, new)


@pytest.mark.anyio
async def test_context_control_grant_cannot_make_foreign_secret_storage_valid(tmp_path):
    await _foreign(tmp_path)


async def _authenticated_materialization_profile(
    plugins, runtime, materializer, operator, context_id, _settings
):
    materializer.registry.gateway_providers["sample"] = IMProviderSpec(
        platform="sample",
        connect_tool_name="connect",
        connect_description="Connect",
        connect_signature="connect()",
        delivery_policy=DeliveryPolicy(
            timeout_seconds=5, max_attempts=1, backoff_seconds=()
        ),
        setup_fields=(
            IMSetupField(key="token", label="Token", secret=True, required=True),
        ),
    )
    materializer.providers = {
        PluginName("sample"): IMPluginConfigProvider(materializer.registry)
    }
    await _operator_store(
        runtime,
        operator,
        context_id,
        "materialization-initial",
        "initial-materialization-value",
    )
    result = await plugins.binding(
        _call("materialization-bind"),
        context_id,
        PluginName("sample"),
        ContextPluginBindingRequest(
            expected_revision=runtime.states[context_id].record.revision,
            decision=ContextPluginBindingDecision.BIND,
            version=PluginVersion("1.0.0"),
        ),
    )
    assert isinstance(result, Success), result
    result = await plugins.patch(
        _call("materialization-profile"),
        context_id,
        PluginName("sample"),
        ContextPluginConfigPatchRequest(
            expected_revision=runtime.states[context_id].record.revision,
            values={
                "profiles": [
                    {
                        "name": "main",
                        "enabled": True,
                        "fields": {},
                        "secret_refs": {"token": {"name": "api"}},
                        "account_identity": {
                            "principal": "native-bot",
                            "service": "https://native.example.test",
                        },
                    }
                ]
            },
        ),
    )
    assert isinstance(result, Success), result
    state = runtime.states[context_id]
    original = next(
        item
        for item in state.record.declarations.plugin_configurations
        if item.name == "sample"
    )
    previous = original.credential_admissions[0]
    binding = next(
        item for item in state.record.declarations.secret_bindings if item.name == "api"
    )
    configuration = IMPluginConfig.model_validate(original.config.values)
    # Isolated successful authenticator input exercises the consumer, not live provider authentication.
    proof = VerifiedMessagingProfile(
        platform="sample",
        profile_name="main",
        owner=IMProfileOwner.context(context_id),
        account_identity=previous.account.account_identity,
        service_identity=previous.account.service_identity,
        verified_fields=(("token", "initial-materialization-value"),),
        authenticated_credential_fields=("token",),
    )
    authenticated = messaging_credential_admissions(
        instance_id=LOCAL_INSTANCE_ID,
        platform="sample",
        owner=proof.owner,
        current=configuration,
        original=configuration,
        original_admissions=(previous,),
        bindings={
            str(binding.name): (previous.credentials[0].binding, binding.revision)
        },
        operator=False,
        authenticated_profile=proof,
    )
    original_edit = runtime.commands[-1].data
    assert isinstance(original_edit, ConfigureContextPlugin)
    command_id = CommandId("native-authentication-fixture")
    edit = original_edit.model_copy(
        update={
            "expected_revision": state.record.revision,
            "configuration": original.model_copy(
                update={
                    "credential_admissions": authenticated,
                    "configuration_message_id": derive_message_id(command_id, 0),
                }
            ),
            "secret_changes": (),
            "message_id": derive_message_id(command_id, 0),
        }
    )
    async with runtime.hold():
        await runtime.commit(
            context_id,
            Command(command_id=command_id, name=runtime.commands[-1].name, data=edit),
        )


@pytest.mark.anyio
@pytest.mark.parametrize("explicit_read", (False, True))
async def test_stale_authenticated_account_cannot_borrow_secret_read_authority(
    tmp_path, explicit_read
):
    async with _fixture(
        tmp_path, profile_setup=_authenticated_materialization_profile
    ) as data:
        (
            runtime,
            _backend,
            operator,
            _host,
            ctx,
            caller,
            _request,
            writes,
            reads,
            batches,
            _access,
        ) = data
        before_record = runtime.states[caller.context_id].record
        admission = next(
            item
            for item in before_record.declarations.plugin_configurations
            if item.name == "sample"
        ).credential_admissions[0]
        metadata = admission.credentials[0].binding
        assert admission.verified_revisions is not None
        verified_revision = admission.verified_revisions[0].revision
        await _operator_store(
            runtime,
            operator,
            caller.context_id,
            "materialization-rotate",
            "latest-materialization-value",
        )
        current_binding = next(
            item
            for item in runtime.states[
                caller.context_id
            ].record.declarations.secret_bindings
            if item.name == metadata.name
        )
        assert current_binding.binding_identity == metadata.binding_identity
        assert current_binding.revision != verified_revision
        rules = [
            ObjectPermissionRuleDraft(
                id=None,
                object=admission.account,
                level=PermissionLevel.READ,
                lifetime=PermissionRuleLifetime.CONTINUING,
            )
        ]
        if explicit_read:
            rules.append(
                ObjectPermissionRuleDraft(
                    id=None,
                    object=secret_binding_object(ctx.instance_id, metadata),
                    level=PermissionLevel.READ,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                )
            )
        result = await operator.patch_permissions(
            _call("materialization-authority"),
            caller.context_id,
            ContextPermissionsPatchRequest(
                expected_revision=runtime.states[caller.context_id].record.revision,
                permissions=PermissionRulesDraft(rules=tuple(rules)),
            ),
        )
        assert isinstance(result, Success), result
        before = (
            len(writes),
            len(reads),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        )
        with pytest.raises(PermissionError, match=r"[Aa]uthenticat"):
            await ctx.run_owned_operations.materialize_secrets(
                SecretMaterializationRequest(
                    bindings=(metadata,), account=admission.account
                )
            )
        assert (
            len(writes),
            len(reads),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        ) == before
        ordinary = SecretMaterializationRequest(bindings=(metadata,))
        resolved = await ctx.run_owned_operations.materialize_secrets(ordinary)
        assert resolved.resolve(str(metadata.name)) == "latest-materialization-value"
        assert len(reads) == before[1] + 1
        assert len(runtime.commands) == before[3]
        assert runtime.states[caller.context_id].communication == before[4]
        result = await operator.patch_permissions(
            _call("materialization-none"),
            caller.context_id,
            ContextPermissionsPatchRequest(
                expected_revision=runtime.states[caller.context_id].record.revision,
                permissions=PermissionRulesDraft(
                    rules=(
                        ObjectPermissionRuleDraft(
                            id=None,
                            object=secret_binding_object(ctx.instance_id, metadata),
                            level=PermissionLevel.NONE,
                            lifetime=PermissionRuleLifetime.CONTINUING,
                        ),
                    )
                ),
            ),
        )
        assert isinstance(result, Success), result
        before_none = (
            len(reads),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        )
        still = await ctx.run_owned_operations.materialize_secrets(ordinary)
        assert still.resolve(str(metadata.name)) == "latest-materialization-value"
        assert (
            len(reads),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        ) == (before_none[0] + 1, *before_none[1:])


@pytest.mark.anyio
@pytest.mark.parametrize("scenario", ("shadow", "stale", "none", "service", "profile"))
async def test_instance_messaging_binding_keeps_its_actual_owner_and_authority(
    tmp_path, scenario
):
    selected = []
    initial_value = "isolated-instance-credential"

    async def instance_profile(
        plugins, runtime, materializer, operator, context_id, settings
    ):
        spec = IMProviderSpec(
            platform="sample",
            connect_tool_name="connect",
            connect_description="Connect",
            connect_signature="connect()",
            delivery_policy=DeliveryPolicy(
                timeout_seconds=5, max_attempts=1, backoff_seconds=()
            ),
            setup_fields=(
                IMSetupField(key="token", label="Token", secret=True, required=True),
            ),
        )
        materializer.registry.gateway_providers["sample"] = spec
        owner = PluginInstanceKey(
            owner_kind=OwnerScopeKind.INSTANCE,
            owner_id="instance",
            name="sample",
            plugin_version="1.0.0",
        ).registry_key
        materializer.registry.register_plugin_config_provider(
            IMPluginConfigProvider(materializer.registry),
            owner=owner,
            plugin_name="sample",
        )
        materializer.registry.mark_owner_loaded(owner)
        instance = FakeInstanceActorRef(
            phase=SetupPhase.COMPLETE, plugin_bindings=(runtime.binding,)
        )
        commands = InstancePluginConfigCommands(materializer.registry, settings)
        # This isolated authenticator input tests the actual consumer, not live provider verification.
        proof = VerifiedMessagingProfile(
            platform="sample",
            profile_name="main",
            owner=IMProfileOwner.instance(),
            account_identity="instance-bot",
            service_identity="https://instance.example.test",
            verified_fields=(("token", initial_value),),
            authenticated_credential_fields=("token",),
        )
        values = {
            "profiles": [
                {
                    "name": "main",
                    "enabled": True,
                    "fields": {"token": initial_value},
                    "account_identity": {
                        "principal": proof.account_identity,
                        "service": proof.service_identity,
                    },
                }
            ]
        }
        await commands.write(
            instance,
            "sample",
            "1.0.0",
            values,
            IdempotencyKey("native-instance-profile"),
            authenticated_profile=proof,
        )
        runtime.state = instance.read_state()
        materializer.providers = {
            PluginName("sample"): IMPluginConfigProvider(materializer.registry)
        }
        bound = await plugins.binding(
            _call("instance-profile-context-pin"),
            context_id,
            PluginName("sample"),
            ContextPluginBindingRequest(
                expected_revision=runtime.states[context_id].record.revision,
                decision=ContextPluginBindingDecision.BIND,
                version=PluginVersion("1.0.0"),
            ),
        )
        assert isinstance(bound, Success), bound
        selected.append((instance, commands, settings))

    async with _fixture(
        tmp_path, profile_setup=instance_profile, instance_defaults=True
    ) as data:
        (
            runtime,
            _backend,
            operator,
            _host,
            ctx,
            caller,
            _request,
            writes,
            reads,
            batches,
            _access,
        ) = data
        instance, commands, settings = selected[0]
        record = next(
            item
            for item in instance.state.plugins.configurations
            if item.name == "sample"
        )
        admission = record.credential_admissions[0]
        metadata = admission.credentials[0].binding
        account = admission.account
        assert metadata.owner == IMProfileOwner.instance()
        await _operator_store(
            runtime,
            operator,
            caller.context_id,
            "same-name-context-shadow",
            "isolated-context-shadow",
            name=str(metadata.name),
        )
        shadow = next(
            item
            for item in runtime.states[
                caller.context_id
            ].record.declarations.secret_bindings
            if item.name == metadata.name
        )
        assert shadow.binding_identity != metadata.binding_identity
        context_metadata = SecretBindingMetadata(
            name=shadow.name,
            owner=IMProfileOwner.context(caller.context_id),
            binding_identity=shadow.binding_identity,
        )
        before_metadata = (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        )
        actual = await ctx.run_owned_operations.read_messaging_secret_bindings(account)
        assert actual == {str(metadata.name): metadata}
        assert (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        ) == before_metadata
        local = await ctx.run_owned_operations.materialize_secrets(
            SecretMaterializationRequest(bindings=(context_metadata,))
        )
        assert local.resolve(str(metadata.name)) == "isolated-context-shadow"
        assert len(reads) == before_metadata[0] + 1
        foreign = SecretMaterializationRequest(bindings=(metadata,))
        before_missing = len(reads)
        foreign_value = await ctx.run_owned_operations.materialize_secrets(foreign)
        assert foreign_value.resolve(str(metadata.name)) == initial_value
        assert len(reads) == before_missing + 1

        async def permissions(level=PermissionLevel.READ):
            result = await operator.patch_permissions(
                _call(f"instance-materialization-{level.value}"),
                caller.context_id,
                ContextPermissionsPatchRequest(
                    expected_revision=runtime.states[caller.context_id].record.revision,
                    permissions=PermissionRulesDraft(
                        rules=(
                            ObjectPermissionRuleDraft(
                                id=None,
                                object=account,
                                level=PermissionLevel.READ,
                                lifetime=PermissionRuleLifetime.CONTINUING,
                            ),
                            ObjectPermissionRuleDraft(
                                id=None,
                                object=secret_binding_object(ctx.instance_id, metadata),
                                level=level,
                                lifetime=PermissionRuleLifetime.CONTINUING,
                            ),
                        )
                    ),
                ),
            )
            assert isinstance(result, Success), result

        await permissions()
        before_positive = len(reads)
        permitted = await ctx.run_owned_operations.materialize_secrets(foreign)
        assert permitted.resolve(str(metadata.name)) == initial_value
        assert len(reads) == before_positive + 1
        requested = SecretMaterializationRequest(bindings=(metadata,), account=account)
        if scenario == "stale":
            prior = next(
                item
                for item in instance.state.settings.secret_bindings
                if item.name == metadata.name
            )
            rotated = await settings.dashboard_write_instance_secret(
                _call("rotate-instance-credential"),
                instance,
                str(metadata.name),
                "isolated-instance-latest",
            )
            assert isinstance(rotated, Success), rotated
            runtime.state = instance.read_state()
            current = next(
                item
                for item in instance.state.settings.secret_bindings
                if item.name == metadata.name
            )
            assert current.binding_identity == prior.binding_identity
            assert current.revision != prior.revision
            before = (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                runtime.states[caller.context_id].communication,
            )
            with pytest.raises(PermissionError, match=r"[Aa]uthenticat"):
                await ctx.run_owned_operations.materialize_secrets(requested)
            assert (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                runtime.states[caller.context_id].communication,
            ) == before
            latest = await ctx.run_owned_operations.materialize_secrets(foreign)
            assert latest.resolve(str(metadata.name)) == "isolated-instance-latest"
            assert len(reads) == before[0] + 1
        elif scenario == "none":
            allowed = await ctx.run_owned_operations.materialize_secrets(requested)
            assert allowed.resolve(str(metadata.name)) == initial_value
            await permissions(PermissionLevel.NONE)
            before = (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                runtime.states[caller.context_id].communication,
            )
            still = await ctx.run_owned_operations.materialize_secrets(requested)
            assert still.resolve(str(metadata.name)) == initial_value
            assert (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                runtime.states[caller.context_id].communication,
            ) == (before[0] + 1, *before[1:])
        elif scenario in {"service", "profile"}:
            if scenario == "service":
                bad_account = account.model_copy(
                    update={"service_identity": "https://forged.example.test"}
                )
            else:
                await commands.write(
                    instance,
                    "sample",
                    "1.0.0",
                    {
                        "profiles": [
                            {
                                "name": "main",
                                "enabled": True,
                                "fields": {},
                                "secret_refs": {"token": {"name": str(metadata.name)}},
                                "account_identity": {
                                    "principal": "replacement-bot",
                                    "service": "https://replacement.example.test",
                                },
                            }
                        ]
                    },
                    IdempotencyKey("replace-instance-source-profile"),
                )
                runtime.state = instance.read_state()
                bad_account = account
            before = (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                runtime.states[caller.context_id].communication,
            )
            with pytest.raises(PermissionError):
                await ctx.run_owned_operations.read_messaging_secret_bindings(
                    bad_account
                )
            with pytest.raises(PermissionError):
                await ctx.run_owned_operations.materialize_secrets(
                    SecretMaterializationRequest(
                        bindings=(metadata,), account=bad_account
                    )
                )
            with pytest.raises(PermissionError):
                await ctx.run_owned_operations.materialize_secrets(
                    SecretMaterializationRequest(bindings=(), account=bad_account)
                )
            empty = await ctx.run_owned_operations.materialize_secrets(
                SecretMaterializationRequest(bindings=())
            )
            with pytest.raises(SecretNotBoundError):
                empty.resolve(str(metadata.name))
            assert (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                runtime.states[caller.context_id].communication,
            ) == before
        else:
            before = len(reads)
            matching = await ctx.run_owned_operations.materialize_secrets(requested)
            assert matching.resolve(str(metadata.name)) == initial_value
            assert len(reads) == before + 1


@pytest.mark.anyio
async def test_inherited_messaging_profile_keeps_its_declaring_context_binding(
    tmp_path,
):
    parent_id = ContextId("parent")

    async def parent_profile(
        plugins, runtime, materializer, operator, context_id, _settings
    ):
        materializer.registry.gateway_providers["sample"] = IMProviderSpec(
            platform="sample",
            connect_tool_name="connect",
            connect_description="Connect",
            connect_signature="connect()",
            delivery_policy=DeliveryPolicy(
                timeout_seconds=5, max_attempts=1, backoff_seconds=()
            ),
            setup_fields=(
                IMSetupField(key="token", label="Token", secret=True, required=True),
            ),
        )
        materializer.providers = {
            PluginName("sample"): IMPluginConfigProvider(materializer.registry)
        }
        await _operator_store(
            runtime,
            operator,
            parent_id,
            "parent-account-secret",
            "isolated-parent-credential",
        )
        configured = await plugins.patch(
            _call("parent-account-profile"),
            parent_id,
            PluginName("sample"),
            ContextPluginConfigPatchRequest(
                expected_revision=runtime.states[parent_id].record.revision,
                values={
                    "profiles": [
                        {
                            "name": "main",
                            "enabled": True,
                            "fields": {},
                            "secret_refs": {"token": {"name": "api"}},
                            "account_identity": {
                                "principal": "parent-bot",
                                "service": "https://parent.example.test",
                            },
                        }
                    ]
                },
            ),
        )
        assert isinstance(configured, Success), configured
        await _operator_store(
            runtime,
            operator,
            context_id,
            "child-same-name-secret",
            "isolated-child-shadow",
        )

    # This controlled initial topology tests consumption, not public Context creation or reparenting.
    async with _fixture(
        tmp_path, profile_setup=parent_profile, parent_context_id=parent_id
    ) as data:
        (
            runtime,
            _backend,
            operator,
            _host,
            ctx,
            caller,
            _request,
            writes,
            reads,
            batches,
            _access,
        ) = data
        parent = runtime.states[parent_id].record
        admission = next(
            item
            for item in parent.declarations.plugin_configurations
            if item.name == "sample"
        ).credential_admissions[0]
        assert admission.authenticated_credential_fields == ()
        assert admission.verified_revisions is None
        metadata = admission.credentials[0].binding
        assert metadata.owner == IMProfileOwner.context(parent_id)
        child_binding = next(
            item
            for item in runtime.states[
                caller.context_id
            ].record.declarations.secret_bindings
            if item.name == metadata.name
        )
        assert child_binding.binding_identity != metadata.binding_identity
        before = (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        )
        selected = await ctx.run_owned_operations.read_messaging_secret_bindings(
            admission.account
        )
        assert selected == {str(metadata.name): metadata}, (
            "Inherited account metadata retargeted to the caller's shadow"
        )
        assert (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        ) == before
        child_metadata = SecretBindingMetadata(
            name=child_binding.name,
            owner=IMProfileOwner.context(caller.context_id),
            binding_identity=child_binding.binding_identity,
        )
        local = await ctx.run_owned_operations.materialize_secrets(
            SecretMaterializationRequest(bindings=(child_metadata,))
        )
        assert local.resolve(str(child_binding.name)) == "isolated-child-shadow"
        assert len(reads) == before[0] + 1
        account_rule = ObjectPermissionRuleDraft(
            id=None,
            object=admission.account,
            level=PermissionLevel.READ,
            lifetime=PermissionRuleLifetime.CONTINUING,
        )
        result = await operator.patch_permissions(
            _call("read-parent-account"),
            caller.context_id,
            ContextPermissionsPatchRequest(
                expected_revision=runtime.states[caller.context_id].record.revision,
                permissions=PermissionRulesDraft(rules=(account_rule,)),
            ),
        )
        assert isinstance(result, Success), result
        before_account = (
            len(reads),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        )
        requested = SecretMaterializationRequest(
            bindings=(metadata,), account=admission.account
        )
        resolved = await ctx.run_owned_operations.materialize_secrets(requested)
        assert resolved.resolve(str(metadata.name)) == "isolated-parent-credential"
        assert len(reads) == before_account[0] + 1
        assert (
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        ) == before_account[1:]
        child_denied = await operator.patch_permissions(
            _call("child-denies-only-its-shadow"),
            caller.context_id,
            ContextPermissionsPatchRequest(
                expected_revision=runtime.states[caller.context_id].record.revision,
                permissions=PermissionRulesDraft(
                    rules=(
                        account_rule,
                        ObjectPermissionRuleDraft(
                            id=None,
                            object=secret_binding_object(
                                ctx.instance_id, child_metadata
                            ),
                            level=PermissionLevel.NONE,
                            lifetime=PermissionRuleLifetime.CONTINUING,
                        ),
                    )
                ),
            ),
        )
        assert isinstance(child_denied, Success), child_denied
        before_child_none = (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        )
        unaffected = await ctx.run_owned_operations.materialize_secrets(requested)
        assert unaffected.resolve(str(metadata.name)) == "isolated-parent-credential"
        child_still = await ctx.run_owned_operations.materialize_secrets(
            SecretMaterializationRequest(bindings=(child_metadata,))
        )
        assert child_still.resolve(str(child_binding.name)) == "isolated-child-shadow"
        assert (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        ) == (before_child_none[0] + 2, *before_child_none[1:])
        denied = await operator.patch_permissions(
            _call("child-denies-parent-secret"),
            caller.context_id,
            ContextPermissionsPatchRequest(
                expected_revision=runtime.states[caller.context_id].record.revision,
                permissions=PermissionRulesDraft(
                    rules=(
                        account_rule,
                        ObjectPermissionRuleDraft(
                            id=None,
                            object=secret_binding_object(ctx.instance_id, metadata),
                            level=PermissionLevel.NONE,
                            lifetime=PermissionRuleLifetime.CONTINUING,
                        ),
                    )
                ),
            ),
        )
        assert isinstance(denied, Success), denied
        before_none = (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        )
        parent_still = await ctx.run_owned_operations.materialize_secrets(requested)
        assert parent_still.resolve(str(metadata.name)) == "isolated-parent-credential"
        assert (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        ) == (before_none[0] + 1, *before_none[1:])

        child_allowed = await ctx.run_owned_operations.materialize_secrets(
            SecretMaterializationRequest(bindings=(child_metadata,))
        )
        assert child_allowed.resolve(str(child_binding.name)) == "isolated-child-shadow"
        assert (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        ) == (before_none[0] + 2, *before_none[1:])


@pytest.mark.anyio
@pytest.mark.parametrize(
    "scenario", ("service-none", "secret-none", "recreate", "providers", "empty")
)
async def test_configured_service_materialization_requires_its_exact_current_authority(
    tmp_path, scenario
):
    selected_instance = []

    async def search_profile(
        _plugins, runtime, materializer, operator, context_id, settings
    ):
        package = next(
            item
            for item in materializer.registry.list_plugin_packages()
            if item.manifest.name == "tool-web"
        )
        command_id = CommandId("native-search-service-pin")
        message_id = derive_message_id(command_id, 0)
        pin = PluginBinding(
            name=PluginName("tool-web"),
            version=PluginVersion(str(package.manifest.version)),
            content_digest=package.content_digest,
            binding_message_id=message_id,
        )
        async with runtime.hold():
            await runtime.commit(
                context_id,
                Command(
                    command_id=command_id,
                    name=CommandName("context.bind_plugin"),
                    data=BindContextPlugin(
                        context_id=context_id,
                        expected_revision=runtime.states[context_id].record.revision,
                        binding=pin,
                        message_id=message_id,
                        occurred_at=runtime.command_time(),
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId(
                                "native-search-service-fixture"
                            ),
                        ),
                    ),
                ),
            )
        owner = PluginInstanceKey(
            owner_kind=OwnerScopeKind.INSTANCE,
            owner_id="instance",
            name="tool-web",
            plugin_version=str(package.manifest.version),
        ).registry_key
        provider = materializer.registry.plugin_config_provider_for_owner(
            "tool-web", "tool-web"
        )
        assert provider is not None
        materializer.registry.register_plugin_config_provider(
            provider, owner=owner, plugin_name="tool-web"
        )
        materializer.registry.mark_owner_loaded(owner)
        materializer.providers = {PluginName("tool-web"): provider}
        instance = FakeInstanceActorRef(
            phase=SetupPhase.COMPLETE, plugin_bindings=(pin,)
        )
        for name in ("TAVILY_API_KEY", "BRAVE_API_KEY"):
            written = await settings.dashboard_write_instance_secret(
                _call("create-instance-" + name),
                instance,
                name,
                "isolated-instance-search-" + name,
            )
            assert isinstance(written, Success), written
        commands = InstancePluginConfigCommands(materializer.registry, settings)
        await commands.write(
            instance,
            "tool-web",
            str(package.manifest.version),
            {"providers": ["tavily"]},
            IdempotencyKey("configured-service-source"),
        )
        runtime.state = instance.read_state()
        await _operator_store(
            runtime,
            operator,
            context_id,
            "service-child-shadow",
            "isolated-child-search-shadow",
            name="TAVILY_API_KEY",
        )
        selected_instance.append(
            (instance, commands, settings, str(package.manifest.version))
        )

    async with _fixture(
        tmp_path, profile_setup=search_profile, instance_defaults=True
    ) as data:
        (
            runtime,
            _backend,
            operator,
            _host,
            ctx,
            caller,
            _request,
            writes,
            reads,
            batches,
            _access,
        ) = data
        instance, commands, settings, version = selected_instance[0]
        before = (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        )
        service = await ctx.run_owned_operations.read_web_search_service(
            WebSearchProvider.TAVILY
        )
        assert (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        ) == before
        assert service.target.owner == IMProfileOwner.instance()
        assert service.credential.owner == IMProfileOwner.instance()
        actual = next(
            item
            for item in instance.state.settings.secret_bindings
            if item.name == "TAVILY_API_KEY"
        )
        assert service.credential.binding_identity == actual.binding_identity
        shadow = next(
            item
            for item in runtime.states[
                caller.context_id
            ].record.declarations.secret_bindings
            if item.name == actual.name
        )
        assert shadow.binding_identity != actual.binding_identity
        shadow_metadata = SecretBindingMetadata(
            name=shadow.name,
            owner=IMProfileOwner.context(caller.context_id),
            binding_identity=shadow.binding_identity,
        )
        local = await ctx.run_owned_operations.materialize_secrets(
            SecretMaterializationRequest(bindings=(shadow_metadata,))
        )
        assert local.resolve(str(shadow.name)) == "isolated-child-search-shadow"
        assert len(reads) == before[0] + 1
        request = SecretMaterializationRequest(
            bindings=(service.credential,), service=service.target
        )
        secret_object = secret_binding_object(ctx.instance_id, service.credential)

        async def grant(key, service_level=None, secret_level=None):
            drafts = tuple(
                ObjectPermissionRuleDraft(
                    id=None,
                    object=target,
                    level=level,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                )
                for target, level in (
                    (service.target, service_level),
                    (secret_object, secret_level),
                )
                if level is not None
            )
            result = await operator.patch_permissions(
                _call(key),
                caller.context_id,
                ContextPermissionsPatchRequest(
                    expected_revision=runtime.states[caller.context_id].record.revision,
                    permissions=PermissionRulesDraft(rules=drafts),
                ),
            )
            assert isinstance(result, Success), result

        for key, service_level, secret_level in (
            ("secret-only", None, PermissionLevel.READ),
            ("service-only", PermissionLevel.READ, None),
        ):
            await grant(key, service_level, secret_level)
            before_partial = (len(reads), len(writes), len(batches))
            partial = await ctx.run_owned_operations.materialize_secrets(request)
            assert (
                partial.resolve(str(actual.name))
                == "isolated-instance-search-TAVILY_API_KEY"
            )
            assert len(reads) == before_partial[0] + 1
            assert (len(writes), len(batches)) == before_partial[1:]
        await grant("service-and-secret", PermissionLevel.READ, PermissionLevel.READ)
        before_positive = (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        )
        permitted = await ctx.run_owned_operations.materialize_secrets(request)
        assert (
            permitted.resolve(str(actual.name))
            == "isolated-instance-search-TAVILY_API_KEY"
        )
        assert (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        ) == (before_positive[0] + 1, *before_positive[1:])
        if scenario in {"service-none", "secret-none"}:
            await grant(
                scenario,
                PermissionLevel.NONE
                if scenario == "service-none"
                else PermissionLevel.READ,
                PermissionLevel.READ
                if scenario == "service-none"
                else PermissionLevel.NONE,
            )
            before_none = (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                runtime.states[caller.context_id].communication,
            )
            still = await ctx.run_owned_operations.materialize_secrets(request)
            assert (
                still.resolve(str(actual.name))
                == "isolated-instance-search-TAVILY_API_KEY"
            )
            assert (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                runtime.states[caller.context_id].communication,
            ) == (before_none[0] + 1, *before_none[1:])
            return
        expected_error = PermissionError
        if scenario == "recreate":
            removed = await settings.dashboard_remove_instance_secret(
                _call("remove-service-key"), instance, str(actual.name)
            )
            assert isinstance(removed, Success), removed
            recreated = await settings.dashboard_write_instance_secret(
                _call("recreate-service-key"),
                instance,
                str(actual.name),
                "isolated-recreated-search-key",
            )
            assert isinstance(recreated, Success), recreated
            runtime.state = instance.read_state()
            current = next(
                item
                for item in instance.state.settings.secret_bindings
                if item.name == actual.name
            )
            assert current.binding_identity != actual.binding_identity
        elif scenario == "providers":
            await commands.write(
                instance,
                "tool-web",
                version,
                {"providers": ["brave"]},
                IdempotencyKey("replace-service-provider"),
            )
            runtime.state = instance.read_state()
            changed = await ctx.run_owned_operations.read_web_search_service(
                WebSearchProvider.BRAVE
            )
            assert changed.target != service.target
            assert changed.credential.name == "BRAVE_API_KEY"
        else:
            request = SecretMaterializationRequest(bindings=(), service=service.target)
        before_refusal = (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        )
        with pytest.raises(expected_error):
            await ctx.run_owned_operations.materialize_secrets(request)
        assert (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        ) == before_refusal


async def _diagnostic():
    scenarios = (
        ("create", lambda root: _creation(root, False)),
        ("race", lambda root: _creation(root, True)),
        ("missing", lambda root: _denied(root, None, False)),
        ("none", lambda root: _denied(root, PermissionLevel.NONE, False)),
        ("new-none", lambda root: _denied(root, PermissionLevel.NONE, True)),
        ("foreign", _foreign),
    )
    for _name, scenario in scenarios:
        with TemporaryDirectory(prefix="prepared-secret-create-") as root:
            await scenario(Path(root))
    print(
        "prepared secret creation native application scenarios passed; no Host runtime or install started"
    )


if __name__ == "__main__":
    asyncio.run(_diagnostic())


async def _native_search_profile(
    captured, route, _plugins, runtime, materializer, operator, context_id, settings
):
    package = next(
        item
        for item in materializer.registry.list_plugin_packages()
        if item.manifest.name == "tool-web"
    )
    command_id = CommandId("native-search-service-pin")
    message_id = derive_message_id(command_id, 0)
    pin = PluginBinding(
        name=PluginName("tool-web"),
        version=PluginVersion(str(package.manifest.version)),
        content_digest=package.content_digest,
        binding_message_id=message_id,
    )
    async with runtime.hold():
        await runtime.commit(
            context_id,
            Command(
                command_id=command_id,
                name=CommandName("context.bind_plugin"),
                data=BindContextPlugin(
                    context_id=context_id,
                    expected_revision=runtime.states[context_id].record.revision,
                    binding=pin,
                    message_id=message_id,
                    occurred_at=runtime.command_time(),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId(
                            "native-search-service-fixture"
                        ),
                    ),
                ),
            ),
        )
    owner = PluginInstanceKey(
        owner_kind=OwnerScopeKind.INSTANCE,
        owner_id="instance",
        name="tool-web",
        plugin_version=str(package.manifest.version),
    ).registry_key
    provider = materializer.registry.plugin_config_provider_for_owner(
        "tool-web", "tool-web"
    )
    assert provider is not None
    materializer.registry.register_plugin_config_provider(
        provider, owner=owner, plugin_name="tool-web"
    )
    materializer.registry.mark_owner_loaded(owner)
    materializer.providers = {PluginName("tool-web"): provider}
    instance = FakeInstanceActorRef(phase=SetupPhase.COMPLETE, plugin_bindings=(pin,))
    for name in ("TAVILY_API_KEY", "BRAVE_API_KEY"):
        written = await settings.dashboard_write_instance_secret(
            _call("create-instance-" + name),
            instance,
            name,
            "isolated-instance-search-" + name,
        )
        assert isinstance(written, Success), written
    commands = InstancePluginConfigCommands(materializer.registry, settings)
    await commands.write(
        instance,
        "tool-web",
        str(package.manifest.version),
        {"providers": ["tavily"] if route == "keyed" else []},
        IdempotencyKey("configured-service-source"),
    )
    runtime.state = instance.read_state()
    await _operator_store(
        runtime,
        operator,
        context_id,
        "service-child-shadow",
        "isolated-child-search-shadow",
        name="TAVILY_API_KEY",
    )
    if route == "model":
        model_package = next(
            item
            for item in materializer.registry.list_plugin_packages()
            if item.manifest.name == "litellm"
        )
        bound = await _plugins.binding(
            _call("native-search-model-package"),
            context_id,
            PluginName("litellm"),
            ContextPluginBindingRequest(
                expected_revision=runtime.states[context_id].record.revision,
                decision=ContextPluginBindingDecision.BIND,
                version=model_package.manifest.version,
            ),
        )
        assert isinstance(bound, Success), bound
        model_owner = PluginInstanceKey(
            owner_kind=OwnerScopeKind.CONTEXT,
            owner_id=context_id,
            name="litellm",
            plugin_version=str(model_package.manifest.version),
        ).registry_key
        # Bind the actual packaged provider declaration in its actual native scope.
        (spec,) = materializer.registry.provider_registry.specs_for_owner("litellm")
        materializer.registry.provider_registry.register(
            spec, owner=model_owner, scope=(OwnerScopeKind.CONTEXT, context_id)
        )
        model_id = runtime.states[context_id].code_runs.admissions[-1].model_id
        assert model_id is not None
        await settings.patch_instance(
            instance,
            ScopedSettingsPatch(
                models=ScopedModelsSettingsPatch(
                    default_model_id=model_id,
                    models=(
                        ModelEntryPatch(
                            model_id=model_id,
                            protocol="responses",
                            model_name="gpt-5.4",
                            api_base="https://isolated-search.example.test/v1",
                            api_key="isolated-native-search-model-key",
                        ),
                    ),
                )
            ),
            IdempotencyKey("native-search-model-source"),
        )
        runtime.state = instance.read_state()
    captured.append((instance, commands, settings, str(package.manifest.version)))


@pytest.mark.anyio
@pytest.mark.parametrize("route", ("keyed", "model"))
@pytest.mark.parametrize(
    "change",
    (
        "rotation",
        "service-none",
        "secret-none",
        "service-revoked",
        "secret-revoked",
        "recreate",
        "settled",
        "wrong-operation",
        "wrong-owner",
        "goal-settled",
        "continuing-parent-settled",
    ),
)
async def test_native_search_admission_materializes_only_its_current_executing_handle(
    tmp_path, route, change
):
    captured = []
    async with _fixture(
        tmp_path,
        profile_setup=partial(_native_search_profile, captured, route),
        instance_defaults=True,
    ) as data:
        (
            runtime,
            _backend,
            operator,
            _host,
            ctx,
            caller,
            _request,
            writes,
            reads,
            batches,
            _access,
        ) = data
        instance, _commands, settings, _version = captured[0]
        operations = ctx.run_owned_operations
        source_id = OperationId("native-search-source")
        source_command = CommandId("native-search-source-request")
        started_command = CommandId("native-search-source-started")
        source = runtime.states[caller.context_id].operations.get(caller.operation_id)
        assert source is not None
        async with runtime.hold():
            await runtime.commit(
                caller.context_id,
                Command(
                    command_id=source_command,
                    name=RECORD_SYSCALL_REQUEST,
                    data=RecordSyscallRequest(
                        context_id=caller.context_id,
                        run_id=caller.run_id,
                        operation_id=source_id,
                        origin=source.origin,
                        host_handle_source_operation_id=None,
                        request=SyscallRequest(
                            name=SyscallName("web.search_start"),
                            result_authority=source.request.result_authority,
                            arguments={
                                "query": "actual native admission",
                                "num_results": 2,
                                "timeout": 30,
                            },
                        ),
                        message_id=derive_message_id(source_command, 0),
                        occurred_at=runtime.command_time(),
                        deadline_at=None,
                    ),
                ),
            )
            await runtime.commit(
                caller.context_id,
                Command(
                    command_id=started_command,
                    name=RECORD_SYSCALL_EXECUTION_STARTED,
                    data=RecordSyscallExecutionStarted(
                        operation_id=source_id,
                        message_id=derive_message_id(started_command, 0),
                        occurred_at=runtime.command_time(),
                    ),
                ),
            )
        operations = replace(operations, operation_id=source_id)
        if route == "keyed":
            selected = await operations.read_web_search_service(
                WebSearchProvider.TAVILY
            )
            target = selected.target
            binding = selected.credential
        else:
            admission = runtime.states[caller.context_id].code_runs.admissions[-1]
            model_id = admission.model_id
            assert model_id is not None
            model = selected_provider_model_metadata(runtime.state.settings, model_id)
            assert model is not None and model.api_key_binding is not None
            before = (len(reads), len(writes), len(batches))
            prepared_search = await operations.prepare_provider_search(
                model, host_configured_egress
            )
            assert (len(reads), len(writes), len(batches)) == before
            target = prepared_search.target
            binding = model.api_key_binding
        secret = secret_binding_object(ctx.instance_id, binding)

        async def grant(
            key, service_level, secret_level, *, lifetime=PermissionRuleLifetime.TASK
        ):
            result = await operator.patch_permissions(
                _call(key),
                caller.context_id,
                ContextPermissionsPatchRequest(
                    expected_revision=runtime.states[caller.context_id].record.revision,
                    permissions=PermissionRulesDraft(
                        rules=tuple(
                            ObjectPermissionRuleDraft(
                                object=obj,
                                level=level,
                                lifetime=lifetime,
                            )
                            for obj, level in (
                                (target, service_level),
                                (secret, secret_level),
                            )
                            if level is not None
                        )
                    ),
                ),
            )
            assert isinstance(result, Success), result

        await grant(
            "native-search-authorize",
            PermissionLevel.READ,
            PermissionLevel.READ,
            lifetime=PermissionRuleLifetime.CONTINUING
            if change == "continuing-parent-settled"
            else PermissionRuleLifetime.TASK,
        )
        before_prepare = (len(reads), len(writes), len(batches))
        if route == "keyed":
            admission = await operations.prepare_search_service(
                WebSearchProvider.TAVILY
            )
        else:
            port = await operations.prepare_provider_search(
                model, host_configured_egress
            )
            admission = port.host_admission
        assert (len(reads), len(writes), len(batches)) == before_prepare
        operation_id = OperationId("native-admitted-search")
        identity = WebSearchIdentity(
            search_id=str(operation_id), query="actual native admission"
        )
        await operations.submit_search_handle(
            HandleOperationSubmission(
                operation_id=operation_id,
                identity=identity,
                operation="web.search",
                timeout_seconds=None,
            ),
            admission,
        )
        recorded = runtime.states[caller.context_id].operations.get(operation_id)
        assert recorded is not None
        assert recorded.phase is OperationPhase.EXECUTING
        assert recorded.context_id == caller.context_id
        assert recorded.run_id == caller.run_id
        assert recorded.request.arguments == {
            "identity": identity.model_dump(mode="json")
        }
        assert recorded.host_admission == admission
        assert recorded.host_source_operation_id == source_id
        restored = ContextState.model_validate_json(
            runtime.states[caller.context_id].model_dump_json()
        ).operations.get(operation_id)
        assert restored is not None
        assert restored.host_admission == admission
        assert restored.host_source_operation_id == source_id
        persisted = CONTEXT_OPERATION.payload_adapter.validate_json(
            CONTEXT_OPERATION.payload_adapter.dump_json(recorded)
        )
        assert persisted.host_admission == admission
        assert persisted.host_source_operation_id == source_id
        public = recorded.public_record().model_dump_json()
        assert str(binding.name) not in public
        assert str(binding.binding_identity) not in public
        if route == "model":
            assert str(model.definition_message_id) not in public
        resolver = await operations.materialize_search_handle(operation_id)
        expected = (
            "isolated-instance-search-TAVILY_API_KEY"
            if route == "keyed"
            else "isolated-native-search-model-key"
        )
        assert resolver.resolve(str(binding.name)) == expected
        if change in {"goal-settled", "continuing-parent-settled"}:
            state = runtime.states[caller.context_id]
            (claim,) = state.code_runs.running
            command_id = CommandId("end-search-owning-code")
            # The end of the code ends no Handle it started; the grants stay.
            returned = SettleCodeRun(
                message_id=derive_message_id(command_id, 0),
                occurred_at=runtime.command_time(),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("native-search-code-end"),
                ),
                settlement=CodeRunSettlement(
                    claim=claim, outcome=CodeRunOutcome.SUCCEEDED
                ),
            )
            previous_epoch = state.record.permission_goal_epoch
            async with runtime.hold():
                await runtime.commit(
                    caller.context_id,
                    Command(
                        command_id=command_id,
                        name=SETTLE_CODE_RUN,
                        data=returned,
                    ),
                )
            ended = runtime.states[caller.context_id]
            assert ended.record.permission_goal_epoch == previous_epoch
            assert ended.operations.get(operation_id).phase is OperationPhase.EXECUTING
            before_retained = (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                ended.communication,
            )
            retained = await operations.materialize_search_handle(operation_id)
            assert retained.resolve(str(binding.name)) == expected
            expected_reads = before_retained[0] + 1
            assert (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                runtime.states[caller.context_id].communication,
            ) == (expected_reads, *before_retained[1:])
            before_new = (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                runtime.states[caller.context_id].communication,
            )
            with pytest.raises(PermissionError):
                if route == "keyed":
                    await operations.prepare_search_service(WebSearchProvider.TAVILY)
                else:
                    await operations.prepare_provider_search(
                        model, host_configured_egress
                    )
            assert (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                runtime.states[caller.context_id].communication,
            ) == before_new
            await grant(
                "deny-retained-search-current-goal",
                PermissionLevel.NONE,
                PermissionLevel.READ,
            )
            before_none = (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                runtime.states[caller.context_id].communication,
            )
            retained_none = await operations.materialize_search_handle(operation_id)
            assert retained_none.resolve(str(binding.name)) == expected
            assert (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                runtime.states[caller.context_id].communication,
            ) == (before_none[0] + 1, *before_none[1:])
            return
        if change == "rotation":
            changed = await settings.dashboard_write_instance_secret(
                _call("rotate-native-search-key"),
                instance,
                str(binding.name),
                "isolated-native-search-rotated-key",
            )
            assert isinstance(changed, Success), changed
            runtime.state = instance.read_state()
            current = next(
                item
                for item in runtime.state.settings.secret_bindings
                if item.name == binding.name
            )
            assert current.binding_identity == binding.binding_identity
            before_read = len(reads)
            rotated = await operations.materialize_search_handle(operation_id)
            assert (
                rotated.resolve(str(binding.name))
                == "isolated-native-search-rotated-key"
            )
            assert len(reads) == before_read + 1
            return
        if change in {
            "service-revoked",
            "secret-revoked",
            "service-none",
            "secret-none",
        }:
            if change in ("service-revoked", "secret-revoked"):
                await grant(
                    "revoke-native-search-positive",
                    None if change == "service-revoked" else PermissionLevel.READ,
                    None if change == "secret-revoked" else PermissionLevel.READ,
                )
            else:
                await grant(
                    "deny-native-search",
                    PermissionLevel.NONE
                    if change == "service-none"
                    else PermissionLevel.READ,
                    PermissionLevel.NONE
                    if change == "secret-none"
                    else PermissionLevel.READ,
                )
            before_open = len(reads)
            opened = await operations.materialize_search_handle(operation_id)
            assert opened.resolve(str(binding.name)) == expected
            assert len(reads) == before_open + 1
            return
        expected_error = PermissionError
        if change == "recreate":
            removed = await settings.dashboard_remove_instance_secret(
                _call("remove-native-search-key"), instance, str(binding.name)
            )
            assert isinstance(removed, Success), removed
            recreated = await settings.dashboard_write_instance_secret(
                _call("recreate-native-search-key"),
                instance,
                str(binding.name),
                "isolated-recreated-native-search-key",
            )
            assert isinstance(recreated, Success), recreated
            runtime.state = instance.read_state()
            current = next(
                item
                for item in runtime.state.settings.secret_bindings
                if item.name == binding.name
            )
            assert current.binding_identity != binding.binding_identity
        elif change == "settled":
            command_id = CommandId("settle-native-search")
            async with runtime.hold():
                await runtime.commit(
                    caller.context_id,
                    Command(
                        command_id=command_id,
                        name=RECORD_SYSCALL_CANCELLED,
                        data=RecordSyscallCancelled(
                            operation_id=operation_id,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=runtime.command_time(),
                            error=SyscallError(
                                code="cancelled",
                                developer=DeveloperDiagnostic(
                                    summary="Native search cancelled"
                                ),
                                agent_sentence="Native search cancelled",
                                category=SyscallErrorCategory.POLICY,
                                details={},
                            ),
                        ),
                    ),
                )
            assert (
                runtime.states[caller.context_id].operations.get(operation_id).phase
                is OperationPhase.SETTLED
            )
        elif change == "wrong-owner":
            # Code that really runs in another Context makes this call.
            foreign_id = ContextId("parent")
            assert foreign_id != caller.context_id
            runtime.states[foreign_id] = _with_calling_code(runtime.states[foreign_id])
            foreign_operation = OperationId("foreign-search-source")
            origin = source.origin
            source_command = CommandId("foreign-search-request")
            start_command = CommandId("foreign-search-started")
            async with runtime.hold():
                await runtime.commit(
                    foreign_id,
                    Command(
                        command_id=source_command,
                        name=RECORD_SYSCALL_REQUEST,
                        data=RecordSyscallRequest(
                            context_id=foreign_id,
                            run_id=None,
                            operation_id=foreign_operation,
                            origin=origin,
                            host_handle_source_operation_id=None,
                            request=SyscallRequest(
                                name=SyscallName("web.search_start"),
                                result_authority=MessageAuthority.RUNTIME,
                                arguments={"query": "foreign source"},
                            ),
                            message_id=derive_message_id(source_command, 0),
                            occurred_at=runtime.command_time(),
                            deadline_at=None,
                        ),
                    ),
                )
                await runtime.commit(
                    foreign_id,
                    Command(
                        command_id=start_command,
                        name=RECORD_SYSCALL_EXECUTION_STARTED,
                        data=RecordSyscallExecutionStarted(
                            operation_id=foreign_operation,
                            message_id=derive_message_id(start_command, 0),
                            occurred_at=runtime.command_time(),
                        ),
                    ),
                )
            operations = replace(
                operations,
                context_id=foreign_id,
                operation_id=foreign_operation,
                operation_origin=origin,
            )
            source = runtime.states[foreign_id].operations.get(foreign_operation)
            assert source is not None and source.phase is OperationPhase.EXECUTING
            assert source.context_id == foreign_id and source.run_id is None
            # The same live source passes the ordinary materializer's source check.
            before_empty = (len(reads), len(writes), len(batches))
            await operations.materialize_secrets(
                SecretMaterializationRequest(bindings=())
            )
            assert (len(reads), len(writes), len(batches)) == before_empty
        else:
            operation_id = caller.operation_id
        before_refusal = (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        )
        with pytest.raises(expected_error) as refused:
            await operations.materialize_search_handle(operation_id)
        if change in {"service-revoked", "secret-revoked"}:
            assert refused.value.reason is PermissionUnavailableReason.SOURCE_NOT_LIVE
            assert tuple(item.object for item in refused.value.requirements) == (
                (target,) if change == "service-revoked" else (secret,)
            )
        assert (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            runtime.states[caller.context_id].communication,
        ) == before_refusal
