"""Prepared secret creation compares the actual binding before backend writes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.builtin_plugins import builtin_registry
from helpers.config_service import build_test_config_service
from helpers.context_plugin_services import _call, _harness, _Materializer, _Runtime
from helpers.held_code_call import (
    HeldLivedContext,
    HeldPorts,
    NoExternalInteraction,
    NoIMSessions,
)
from helpers.held_contexts import HeldContext
from helpers.long_context_history import MODEL_ID
from helpers.native_filesystem_views import HeldViewLookup
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.process_scratch import process_scratch_for_tests
from helpers.recorded_call_operations import recorded_call_operations, with_call
from helpers.requester_approval import UnexpectedRequesterApprovalTargets
from helpers.run_operation_services import file_watch_authority
from helpers.setup_service import FakeInstanceActorRef
from perdura.abi.context_resources import (
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextHostOperation,
    ContextStoreSecretRequest,
)
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.filesystem_plan import ExecutionFilesystemPlan
from perdura.abi.execution.handle_work import HandleWorkFailed
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.syscall import (
    DeveloperDiagnostic,
    OperationOutcome,
    OperationOutcomeUnknown,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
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
from perdura.abi.tool.availability import AgentRole
from perdura.app.config.scoped_settings import (
    ScopedSettingsPatch,
)
from perdura.app.configured_search_service import select_configured_search_service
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
from perdura.infra.plugin.validation_sandbox import run_sandbox_checks
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.infra.runtime.effects.driver_call import DriverCall
from perdura.infra.runtime.effects.outcomes import (
    redact_syscall_request,
)
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.infra.runtime.execution.run_owned_operations import RunOwnedOperations
from perdura.infra.runtime.inference.registry import selected_provider_model_metadata
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.plugin_commands import (
    BindContextPlugin,
    ConfigureContextPlugin,
)
from perdura.kernel.context.rows import CODE_RUN_CLAIM, INFERENCE, MESSAGE, OPERATION
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings import instance_execution_settings_with_origin
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.plugins.builtin.im.config_provider import IMPluginConfigProvider
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    PluginName,
    PluginVersion,
    RuntimeComponentId,
    SecretName,
)
from perdura.primitive.setup_phase import SetupPhase
from pydantic import SecretStr
from returns.result import Success


def _rows(runtime, context_id, question):
    return runtime.contexts.at(context_id).ask(question)


def _operation(runtime, context_id, operation_id):
    return _rows(
        runtime, context_id, lambda rows: rows.get(OPERATION, str(operation_id))
    )


def _messages(runtime, context_id):
    return _rows(runtime, context_id, lambda rows: rows.all(MESSAGE))


def _admitted_model(runtime, context_id):
    (admission,) = _rows(runtime, context_id, lambda rows: rows.all(INFERENCE))
    return admission.model_id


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
                runtime.contexts,
                coordinator=runtime.coordinator,
                defaults=lambda: instance_execution_settings_with_origin(
                    runtime.state.settings,
                    plugin_configurations=runtime.state.plugins.configurations,
                ),
                materializer=materializer,
            )
        context_id = ContextId("caller")
        runtime.contexts.add(
            HeldContext(
                ContextRecord(
                    context_id=context_id,
                    parent_context_id=parent_context_id,
                    layer=AgentRole.PERSONAL,
                    title="Caller",
                    instructions="",
                    opened_message_id=None,
                    provisioning_message_id=MessageId("context-provisioned"),
                    declarations=ContextDeclarations(
                        settings=ExecutionSettings(sandbox=SandboxMode.WORKSPACE_WRITE)
                    ),
                )
            )
        )
        lived = HeldLivedContext(runtime, context_id, model_id=MODEL_ID)
        await lived.opens()
        heard = await lived.hears("Store it")
        claim = await lived.runs("code", await lived.answers(heard))
        target = ContextId("parent") if foreign else context_id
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
        source = await lived.calls(claim, str(recorded.name), dict(recorded.arguments))
        caller = ContextCaller(
            context_id=context_id, run_id=None, operation_id=source.operation_id
        )
        config = build_test_config_service(
            root,
            secret_backend=backend,
            instance_state=lambda: runtime.state,
            plugin_registry=registry,
        )
        settings = SettingsUseCases(backend, config)
        operator = ContextSettingsUseCases(
            runtime,
            config,
            settings=settings,
        )
        ports = HeldPorts(runtime)
        access = LocalContextExecutionAccess(
            contexts=ports,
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
            reads=MagicMock(),
            settings=MagicMock(),
            plugins=MagicMock(),
            capabilities=MagicMock(),
            run_control=MagicMock(),
            lifecycle=MagicMock(),
            messages=MagicMock(),
        )
        live = ContextLivePermissions(caller.context_id, ports)
        projection = ContextFilesystemProjection(
            context_id=caller.context_id,
            run_id=None,
            workdir=root,
            workspace_access=FileAccess.READ_WRITE,
            shared_root=root / "shared",
            user_root=root,
            workspace_namespace=FilesystemNamespace.HOST,
            user_namespace=FilesystemNamespace.HOST,
        )
        assert runtime.queries is not None
        services = dict(
            requester_targets=UnexpectedRequesterApprovalTargets(),
            context_messages=MagicMock(),
            filesystem_projection=projection,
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
            configurations=runtime.queries,
        )
        operations = recorded_call_operations(
            services,
            contexts=ports,
            access=access,
            commands=ports,
            coordinator=runtime.coordinator,
            context_id=caller.context_id,
            operation_id=caller.operation_id,
            operation_origin=source.origin,
            instance_root=root,
            clock=runtime.command_time,
            deadline_factory=actor_test_deadline,
            user_timezone="UTC",
            secret_backend=backend,
        )
        assert runtime.queries is not None
        queries = runtime.queries

        @asynccontextmanager
        async def current_file_policy() -> AsyncIterator[CurrentFilePolicy]:
            async with runtime.coordinator.hold():
                current = await ports.now(caller.context_id)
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
            filesystem_projection=projection,
            filesystem_views=HeldViewLookup(),
            file_policy_resolver=current_file_policy,
            execution_profile_resolver=reject_execution_profile,
            runtime_root=context_runtime_root(root, caller.context_id),
            environment_root=root / "environment",
            media_inputs_root=root / "media",
            shared_dir=root / "shared",
            settings=queries.resident_configuration(caller.context_id).settings,
            process_boundary_resolver=lambda: SHARED_LOOPBACK_BOUNDARY,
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
                    validate_declarations=run_sandbox_checks,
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
            _messages(runtime, caller.context_id),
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
            _messages(runtime, caller.context_id),
        ) == before
        ordinary = SecretMaterializationRequest(bindings=(metadata,))
        resolved = await ctx.run_owned_operations.materialize_secrets(ordinary)
        assert resolved.resolve(str(metadata.name)) == "latest-materialization-value"
        assert len(reads) == before[1] + 1
        assert len(runtime.commands) == before[3]
        assert _messages(runtime, caller.context_id) == before[4]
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
            _messages(runtime, caller.context_id),
        )
        still = await ctx.run_owned_operations.materialize_secrets(ordinary)
        assert still.resolve(str(metadata.name)) == "latest-materialization-value"
        assert (
            len(reads),
            len(runtime.commands),
            _messages(runtime, caller.context_id),
        ) == (before_none[0] + 1, *before_none[1:])


def _stated(text: str) -> SyscallError:
    return SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("provider_refused"),
        developer=DeveloperDiagnostic(summary=text),
        agent_sentence=text,
        details={"answer": {"header": text}},
    )


@dataclass(frozen=True)
class _SecretUser:
    """A driver that is handed a secret and lets its value out in one way."""

    operations: RunOwnedOperations
    binding: SecretBindingMetadata
    ends: str

    async def dispatch(self, request, ctx, entry=None):
        resolver = await self.operations.materialize_secrets(
            SecretMaterializationRequest(bindings=(self.binding,))
        )
        text = f"Bearer {resolver.resolve(str(self.binding.name))} was refused"
        if self.ends == "raises":
            raise RuntimeError(text)
        if self.ends == "work failed":
            raise HandleWorkFailed(_stated(text))
        if self.ends == "outcome unknown":
            raise OperationOutcomeUnknown(_stated(text))
        return SyscallResult(value={"header": text})


@pytest.mark.anyio
@pytest.mark.parametrize(
    "ends", ("raises", "work failed", "outcome unknown", "returns")
)
async def test_an_error_holds_no_secret_its_call_was_handed(tmp_path, ends):
    async with _fixture(
        tmp_path, profile_setup=_authenticated_materialization_profile
    ) as (runtime, _backend, operator, _host, ctx, caller, *_rest):
        binding = (
            next(
                item
                for item in runtime.states[
                    caller.context_id
                ].record.declarations.plugin_configurations
                if item.name == "sample"
            )
            .credential_admissions[0]
            .credentials[0]
            .binding
        )
        await _operator_store(
            runtime, operator, caller.context_id, "handed-out", "handed-out-value"
        )
        operations = ctx.run_owned_operations
        outcome = await DriverCall(
            _SecretUser(operations, binding, ends), ctx, operations.call
        ).run(ctx.request, operation_id=ctx.operation_id)
        if ends == "returns":
            # A driver returns a value on purpose.
            assert outcome.result.value == {
                "header": "Bearer handed-out-value was refused"
            }
            return
        assert "handed-out-value" not in outcome.model_dump_json()
        assert "Bearer <secret:agent-input> was refused" in outcome.error.agent_sentence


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
            _messages(runtime, caller.context_id),
        )
        actual = await ctx.run_owned_operations.read_messaging_secret_bindings(account)
        assert actual == {str(metadata.name): metadata}
        assert (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            _messages(runtime, caller.context_id),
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
                _messages(runtime, caller.context_id),
            )
            with pytest.raises(PermissionError, match=r"[Aa]uthenticat"):
                await ctx.run_owned_operations.materialize_secrets(requested)
            assert (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                _messages(runtime, caller.context_id),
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
                _messages(runtime, caller.context_id),
            )
            still = await ctx.run_owned_operations.materialize_secrets(requested)
            assert still.resolve(str(metadata.name)) == initial_value
            assert (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                _messages(runtime, caller.context_id),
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
                _messages(runtime, caller.context_id),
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
                _messages(runtime, caller.context_id),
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
            _messages(runtime, caller.context_id),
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
            _messages(runtime, caller.context_id),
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
            _messages(runtime, caller.context_id),
        )
        requested = SecretMaterializationRequest(
            bindings=(metadata,), account=admission.account
        )
        resolved = await ctx.run_owned_operations.materialize_secrets(requested)
        assert resolved.resolve(str(metadata.name)) == "isolated-parent-credential"
        assert len(reads) == before_account[0] + 1
        assert (
            len(runtime.commands),
            _messages(runtime, caller.context_id),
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
            _messages(runtime, caller.context_id),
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
            _messages(runtime, caller.context_id),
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
            _messages(runtime, caller.context_id),
        )
        parent_still = await ctx.run_owned_operations.materialize_secrets(requested)
        assert parent_still.resolve(str(metadata.name)) == "isolated-parent-credential"
        assert (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            _messages(runtime, caller.context_id),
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
            _messages(runtime, caller.context_id),
        ) == (before_none[0] + 2, *before_none[1:])


async def _configured_search_service(runtime, context_id, operations, provider):
    queries = operations.call.configurations
    assert queries is not None
    async with operations.call.coordinator.hold():
        lineage = await queries.lineage_for_held(runtime.states[context_id])
        configuration = await queries.prepared_lineage(lineage)
    selected = select_configured_search_service(
        configuration,
        lineage=lineage,
        instance=operations.secrets.instance_state(),
        inheritance_units=queries.runtime_for(
            configuration
        ).registry.plugin_config_inheritance_units("tool-web"),
    )
    assert selected is not None and selected.provider == provider
    return selected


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
        # The Host's own registry: building a Context's view never writes to it.
        commands = InstancePluginConfigCommands(builtin_registry(), settings)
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
            _messages(runtime, caller.context_id),
        )
        service = await _configured_search_service(
            runtime,
            caller.context_id,
            ctx.run_owned_operations,
            WebSearchProvider.TAVILY,
        )
        assert (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            _messages(runtime, caller.context_id),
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
            _messages(runtime, caller.context_id),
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
            _messages(runtime, caller.context_id),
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
                _messages(runtime, caller.context_id),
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
                _messages(runtime, caller.context_id),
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
            changed = await _configured_search_service(
                runtime,
                caller.context_id,
                ctx.run_owned_operations,
                WebSearchProvider.BRAVE,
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
            _messages(runtime, caller.context_id),
        )
        with pytest.raises(expected_error):
            await ctx.run_owned_operations.materialize_secrets(request)
        assert (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            _messages(runtime, caller.context_id),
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
        model_id = _admitted_model(runtime, context_id)
        assert model_id is not None
        await settings.patch_instance(
            instance,
            ScopedSettingsPatch.of(
                {
                    "default_model_id": model_id,
                    "models": (
                        ModelEntryPatch(
                            model_id=model_id,
                            protocol="responses",
                            model_name="gpt-5.4",
                            api_base="https://isolated-search.example.test/v1",
                            api_key="isolated-native-search-model-key",
                        ),
                    ),
                }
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
        source = _operation(runtime, caller.context_id, caller.operation_id)
        assert source is not None
        lived = HeldLivedContext(runtime, caller.context_id)
        (claim,) = _rows(
            runtime, caller.context_id, lambda rows: rows.all(CODE_RUN_CLAIM)
        )
        started = await lived.calls(
            claim,
            "web.search_start",
            {"query": "actual native admission", "num_results": 2, "timeout": 30},
        )
        source_id = started.operation_id
        operations = with_call(operations, operation_id=source_id)
        if route == "keyed":
            selected = await _configured_search_service(
                runtime, caller.context_id, operations, WebSearchProvider.TAVILY
            )
            target = selected.target
            binding = selected.credential
        else:
            model_id = _admitted_model(runtime, caller.context_id)
            assert model_id is not None
            model = selected_provider_model_metadata(runtime.state.settings, model_id)
            assert model is not None and model.api_key_binding is not None
            before = (len(reads), len(writes), len(batches))
            prepared_search = await operations.search.prepare_provider_search(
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
            admission = await operations.search.prepare_search_service(
                WebSearchProvider.TAVILY
            )
        else:
            port = await operations.search.prepare_provider_search(
                model, host_configured_egress
            )
            admission = port.host_admission
        assert (len(reads), len(writes), len(batches)) == before_prepare
        operation_id = source_id
        recorded = _operation(runtime, caller.context_id, operation_id)
        assert recorded is not None
        assert recorded.phase is OperationPhase.EXECUTING
        assert recorded.context_id == caller.context_id
        assert recorded.run_id == caller.run_id
        public = recorded.public_record().model_dump_json()
        assert str(binding.name) not in public
        assert str(binding.binding_identity) not in public
        if route == "model":
            assert str(model.definition_message_id) not in public
        resolver = await operations.search.running_search_secrets(admission)
        expected = (
            "isolated-instance-search-TAVILY_API_KEY"
            if route == "keyed"
            else "isolated-native-search-model-key"
        )
        assert resolver.resolve(str(binding.name)) == expected
        if change in {"goal-settled", "continuing-parent-settled"}:
            # The end of the code ends no Handle it started; the grants stay.
            previous_epoch = runtime.states[
                caller.context_id
            ].record.permission_goal_epoch
            await lived.ends(claim)
            ended = runtime.states[caller.context_id]
            assert ended.record.permission_goal_epoch == previous_epoch
            assert (
                _operation(runtime, caller.context_id, operation_id).phase
                is OperationPhase.EXECUTING
            )
            before_retained = (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                _messages(runtime, caller.context_id),
            )
            retained = await operations.search.running_search_secrets(admission)
            assert retained.resolve(str(binding.name)) == expected
            expected_reads = before_retained[0] + 1
            assert (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                _messages(runtime, caller.context_id),
            ) == (expected_reads, *before_retained[1:])
            before_new = (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                _messages(runtime, caller.context_id),
            )
            with pytest.raises(PermissionError):
                if route == "keyed":
                    await operations.search.prepare_search_service(
                        WebSearchProvider.TAVILY
                    )
                else:
                    await operations.search.prepare_provider_search(
                        model, host_configured_egress
                    )
            assert (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                _messages(runtime, caller.context_id),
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
                _messages(runtime, caller.context_id),
            )
            retained_none = await operations.search.running_search_secrets(admission)
            assert retained_none.resolve(str(binding.name)) == expected
            assert (
                len(reads),
                len(writes),
                len(batches),
                len(runtime.commands),
                _messages(runtime, caller.context_id),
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
            rotated = await operations.search.running_search_secrets(admission)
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
            opened = await operations.search.running_search_secrets(admission)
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
            await lived.breaks(
                _operation(runtime, caller.context_id, operation_id),
                OperationOutcome.CANCELLED,
            )
            assert (
                _operation(runtime, caller.context_id, operation_id).phase
                is OperationPhase.SETTLED
            )
        elif change == "wrong-owner":
            # Code that really runs in another Context makes this call.
            foreign_id = ContextId("parent")
            assert foreign_id != caller.context_id
            elsewhere = HeldLivedContext(runtime, foreign_id)
            running = await elsewhere.runs("foreign-code")
            called = await elsewhere.calls(
                running, "web.search_start", {"query": "foreign source"}
            )
            foreign_operation, origin = called.operation_id, called.origin
            operations = with_call(
                operations,
                context_id=foreign_id,
                operation_id=foreign_operation,
                operation_origin=origin,
            )
            source = _operation(runtime, foreign_id, foreign_operation)
            assert source is not None and source.phase is OperationPhase.EXECUTING
            assert source.context_id == foreign_id and source.run_id is None
            # The same live source passes the ordinary materializer's source check.
            before_empty = (len(reads), len(writes), len(batches))
            await operations.materialize_secrets(
                SecretMaterializationRequest(bindings=())
            )
            assert (len(reads), len(writes), len(batches)) == before_empty
            # But it cannot act for a search of this Context.
            operations = with_call(operations, operation_id=source_id)
        else:
            operations = with_call(operations, operation_id=caller.operation_id)
        before_refusal = (
            len(reads),
            len(writes),
            len(batches),
            len(runtime.commands),
            _messages(runtime, caller.context_id),
        )
        with pytest.raises(expected_error) as refused:
            await operations.search.running_search_secrets(admission)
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
            _messages(runtime, caller.context_id),
        ) == before_refusal
