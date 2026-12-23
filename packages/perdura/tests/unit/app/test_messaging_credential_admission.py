"""Native writers, rather than profile JSON, establish credential admissions."""

from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.config_service import build_test_config_service
from helpers.context_plugin_services import _call, _harness
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.plugin.credential_admission import MessagingCredentialAdmissionOrigin
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMProviderSpec,
    IMSetupField,
)
from perdura.abi.plugin.im_profile import IMPluginConfig
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.context_plugin_use_cases import ContextPluginUseCases
from perdura.app.messaging_credential_admission import (
    VerifiedMessagingProfile,
    messaging_credential_admissions,
    require_verified_profile_source,
)
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.dashboard.context_plugins import ContextPluginConfigPatchRequest
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretCommandIdReuseDetected,
)
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.plugin.validator import validate_plugin_declaration_shape
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.plugin_commands import ConfigureContextPlugin
from perdura.kernel.legacy.runs import run_by_id
from perdura.plugins.builtin.im.config_provider import IMPluginConfigProvider
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId, OperationId, PluginName, RunId
from returns.result import Success


@pytest.mark.anyio
async def test_operator_admission_uses_actual_binding_and_agent_copy_cannot_mint(
    tmp_path, monkeypatch
):
    service, runtime, backend, materializer = _harness(tmp_path, agent=True)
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
            IMSetupField(key="z_optional", label="Optional credential", secret=True),
        ),
    )
    materializer.registry.gateway_providers["sample"] = spec
    materializer.providers = {
        PluginName("sample"): IMPluginConfigProvider(materializer.registry)
    }
    result = await service.patch(
        _call("operator-messaging-profile"),
        ContextId("parent"),
        PluginName("sample"),
        ContextPluginConfigPatchRequest(
            expected_revision=runtime.states[ContextId("parent")].record.revision,
            values={
                "profiles": [
                    {
                        "name": "main",
                        "enabled": True,
                        "fields": {
                            "token": "isolated-operator-credential",
                            "z_optional": "isolated-optional-credential",
                        },
                        "account_identity": {
                            "principal": "public-bot",
                            "service": "https://fake.example.test",
                        },
                    }
                ],
            },
        ),
    )
    assert isinstance(result, Success), result
    parent = runtime.states[ContextId("parent")].record
    original = parent.declarations.plugin_configurations[0]
    admission = original.credential_admissions[0]
    actual_binding = parent.declarations.secret_bindings[0]
    assert admission.origin is MessagingCredentialAdmissionOrigin.OPERATOR_WRITER
    assert admission.account.owner == IMProfileOwner.context(ContextId("parent"))
    assert (
        admission.credentials[0].binding.binding_identity
        == actual_binding.binding_identity
    )
    assert admission.verified_revisions is None

    def refuse_value_read(*arguments):
        raise AssertionError("Admission attempted a plaintext backend read")

    monkeypatch.setattr(backend, "resolve", refuse_value_read)
    with pytest.raises(ValueError, match="operator"):
        await service.configure_agent(
            ContextCaller(
                context_id=ContextId("leaf"),
                run_id=RunId("agent"),
                operation_id=OperationId("configure"),
            ),
            ContextId("leaf"),
            PluginName("sample"),
            ContextPluginConfigPatchRequest.model_validate(
                {
                    "expected_revision": runtime.states[
                        ContextId("leaf")
                    ].record.revision,
                    "values": original.config.values,
                }
            ),
            idempotency_key=IdempotencyKey("agent-copied-profile"),
        )
    assert (
        runtime.states[ContextId("leaf")].record.declarations.plugin_configurations
        == ()
    )
    await service.configure_agent(
        ContextCaller(
            context_id=ContextId("leaf"),
            run_id=RunId("agent"),
            operation_id=OperationId("configure"),
        ),
        ContextId("leaf"),
        PluginName("sample"),
        ContextPluginConfigPatchRequest.model_validate(
            {
                "expected_revision": runtime.states[ContextId("leaf")].record.revision,
                "values": {
                    "profiles": [
                        {
                            "name": "borrowed",
                            "enabled": True,
                            "fields": {},
                            "secret_refs": {
                                "token": {"name": str(actual_binding.name)}
                            },
                        }
                    ],
                    "credential_admissions": [admission.model_dump(mode="json")],
                },
            }
        ),
        idempotency_key=IdempotencyKey("agent-untrusted-admission"),
    )
    leaf_config = runtime.states[
        ContextId("leaf")
    ].record.declarations.plugin_configurations[0]
    assert leaf_config.credential_admissions == ()
    assert "credential_admissions" not in leaf_config.config.values

    config = IMPluginConfig.model_validate(original.config.values)
    binding = admission.credentials[0].binding
    actual_bindings = {
        str(item.name): item for item in parent.declarations.secret_bindings
    }
    selected = {
        str(item.binding.name): (
            item.binding,
            actual_bindings[str(item.binding.name)].revision,
        )
        for item in admission.credentials
    }
    proof = VerifiedMessagingProfile(
        platform="sample",
        profile_name="main",
        owner=admission.account.owner,
        account_identity="public-bot",
        service_identity="https://fake.example.test",
        verified_fields=(
            ("token", "isolated-operator-credential"),
            ("z_optional", "isolated-optional-credential"),
        ),
        authenticated_credential_fields=("token",),
    )
    source = IMPluginConfig.model_validate(
        {
            "profiles": [
                {
                    "name": "main",
                    "enabled": True,
                    "fields": dict(proof.verified_fields),
                    "account_identity": {
                        "principal": "public-bot",
                        "service": "https://fake.example.test",
                    },
                }
            ]
        }
    )
    require_verified_profile_source(
        proof, platform="sample", owner=admission.account.owner, configuration=source
    )
    with pytest.raises(PermissionError):
        require_verified_profile_source(
            replace(proof, verified_fields=(("token", "changed"),)),
            platform="sample",
            owner=admission.account.owner,
            configuration=source,
        )
    authenticated = messaging_credential_admissions(
        instance_id=LOCAL_INSTANCE_ID,
        platform="sample",
        owner=admission.account.owner,
        current=config,
        original=config,
        original_admissions=(admission,),
        bindings=selected,
        operator=False,
        authenticated_profile=proof,
    )[0]
    assert authenticated.account == admission.account
    assert len(authenticated.credentials) == 2
    assert authenticated.verified_revisions is not None
    assert len(authenticated.verified_revisions) == 1
    assert authenticated.verified_revisions[0].field_name == "token"
    assert authenticated.verified_revisions[0].revision == actual_binding.revision
    committed_command = runtime.commands[0]
    committed_edit = committed_command.data
    assert isinstance(committed_edit, ConfigureContextPlugin)
    changed_proof = committed_edit.model_copy(
        update={
            "configuration": committed_edit.configuration.model_copy(
                update={
                    "credential_admissions": (authenticated,),
                }
            ),
        }
    )
    async with runtime.hold():
        with pytest.raises(ValueError, match="identity was reused"):
            await runtime.commit(
                ContextId("parent"),
                committed_command.model_copy(update={"data": changed_proof}),
            )
    rotated_result = await service.patch(
        _call("operator-credential-rotation"),
        ContextId("parent"),
        PluginName("sample"),
        ContextPluginConfigPatchRequest(
            expected_revision=parent.revision,
            values={
                "profiles": [
                    {
                        "name": "main",
                        "enabled": True,
                        "fields": {
                            "token": "isolated-rotated-credential",
                            "z_optional": "isolated-optional-credential",
                        },
                        "account_identity": {
                            "principal": "public-bot",
                            "service": "https://fake.example.test",
                        },
                    }
                ]
            },
        ),
    )
    assert isinstance(rotated_result, Success), rotated_result
    actual_rotated = runtime.states[
        ContextId("parent")
    ].record.declarations.secret_bindings[0]
    assert actual_rotated.binding_identity == actual_binding.binding_identity
    assert actual_rotated.revision != actual_binding.revision
    rotated = messaging_credential_admissions(
        instance_id=LOCAL_INSTANCE_ID,
        platform="sample",
        owner=admission.account.owner,
        current=config,
        original=config,
        original_admissions=(authenticated,),
        bindings={**selected, str(binding.name): (binding, actual_rotated.revision)},
        operator=False,
        authenticated_profile=None,
    )[0]
    assert rotated == authenticated
    assert rotated.verified_revisions is not None
    assert rotated.verified_revisions[0].revision != actual_rotated.revision


@pytest.mark.anyio
async def test_settled_replay_keeps_original_binding_intent_and_newer_state(
    tmp_path, monkeypatch
):
    service, runtime, backend, materializer = _harness(tmp_path, agent=True)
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
            IMSetupField(key="extra", label="Optional credential", secret=True),
        ),
    )
    materializer.registry.gateway_providers["sample"] = spec
    materializer.providers = {
        PluginName("sample"): IMPluginConfigProvider(materializer.registry)
    }
    context_id = ContextId("leaf")
    original_configuration = run_by_id(
        runtime.states[context_id], RunId("agent")
    ).configuration
    values = {
        "profiles": [
            {
                "name": "main",
                "enabled": True,
                "fields": {"token": "isolated-original-retry-value"},
                "account_identity": {
                    "principal": "public-bot",
                    "service": "https://fake.example.test",
                },
            }
        ]
    }
    first = await service.patch(
        _call("im-setup-lifecycle:isolated-replay"),
        context_id,
        PluginName("sample"),
        ContextPluginConfigPatchRequest(
            expected_revision=runtime.states[context_id].record.revision, values=values
        ),
    )
    assert isinstance(first, Success), first
    original_command = runtime.commands[-1]
    receipt = runtime.receipts[original_command.command_id]
    original_binding = runtime.states[context_id].record.declarations.secret_bindings[0]
    newer_values = IMPluginConfig.model_validate(values)
    newer_profile = newer_values.profiles[0].model_copy(
        update={"fields": {"token": "isolated-newer-value"}}
    )
    rotated = await service.patch(
        _call("newer-credential-rotation"),
        context_id,
        PluginName("sample"),
        ContextPluginConfigPatchRequest.model_validate(
            {
                "expected_revision": runtime.states[context_id].record.revision,
                "values": IMPluginConfig(profiles=(newer_profile,)).model_dump(
                    mode="json"
                ),
            }
        ),
    )
    assert isinstance(rotated, Success), rotated
    newer_state = runtime.states[context_id]
    assert (
        newer_state.record.declarations.secret_bindings[0].revision
        != original_binding.revision
    )
    writes = tuple(runtime.commands)
    value_reads = 0

    def reject_value_read(*arguments):
        nonlocal value_reads
        value_reads += 1
        raise AssertionError("A replay attempted a plaintext backend read")

    monkeypatch.setattr(backend, "resolve", reject_value_read)
    config = build_test_config_service(
        tmp_path,
        secret_backend=backend,
        instance_state=lambda: runtime.state,
        plugin_registry=materializer.registry,
    )
    settings = SettingsUseCases(backend, config)
    prepare = AsyncMock(wraps=settings.prepare_context_secret_batch)
    monkeypatch.setattr(settings, "prepare_context_secret_batch", prepare)

    class ReplayAccess:
        async def read_im_setup_continuation_receipt(
            self, selected_context, lifecycle, session, command
        ):
            assert selected_context == context_id
            assert lifecycle == OperationId("isolated-replay")
            assert session == "isolated-session"
            assert command == original_command.command_id
            return receipt

        async def im_setup_continuation_replay_configuration(self, *arguments):
            return original_configuration

        async def im_setup_continuation_replay_profile_name(self, *arguments):
            return "main"

        async def im_setup_continuation_state(self, *arguments):
            raise AssertionError("A settled retry reauthorized the active source")

    replay_service = ContextPluginUseCases(
        runtime,
        configurations=runtime.queries,
        plugins=PluginUseCases(
            materializer.registry,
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
        ),
        settings=settings,
        config=config,
        secret_backend=backend,
        agent_access=ReplayAccess(),
    )

    async def replay(candidate_values, proof=None):
        await replay_service.configure_im_setup_continuation(
            context_id,
            OperationId("isolated-replay"),
            "isolated-session",
            "sample",
            candidate_values,
            1.0,
            proof,
        )

    await replay(values)
    assert prepare.await_count == 1
    assert prepare.call_args.kwargs["command_id"] == original_command.command_id
    assert prepare.call_args.kwargs["binding_identities"] == (
        (original_binding.name, original_binding.binding_identity),
    )
    assert runtime.states[context_id] == newer_state
    assert tuple(runtime.commands) == writes

    proof = VerifiedMessagingProfile(
        platform="sample",
        profile_name="main",
        owner=IMProfileOwner.context(context_id),
        account_identity="public-bot",
        service_identity="https://fake.example.test",
        verified_fields=(("token", "isolated-original-retry-value"),),
        authenticated_credential_fields=("token",),
    )
    with pytest.raises(PermissionError):
        await replay(values, proof)
    assert prepare.await_count == 1
    public_profile = (
        IMPluginConfig.model_validate(values)
        .profiles[0]
        .model_copy(
            update={
                "account_identity": IMAccountPermissionIdentity(
                    principal="changed-public-account",
                    service="https://fake.example.test",
                ),
            }
        )
    )
    with pytest.raises(PermissionError):
        await replay(IMPluginConfig(profiles=(public_profile,)).model_dump(mode="json"))
    assert prepare.await_count == 1
    extra_profile = (
        IMPluginConfig.model_validate(values)
        .profiles[0]
        .model_copy(
            update={
                "fields": {
                    "token": "isolated-original-retry-value",
                    "extra": "unadmitted-extra-field",
                },
            }
        )
    )
    with pytest.raises(PermissionError):
        await replay(IMPluginConfig(profiles=(extra_profile,)).model_dump(mode="json"))
    assert prepare.await_count == 1
    changed_bytes = (
        IMPluginConfig.model_validate(values)
        .profiles[0]
        .model_copy(
            update={
                "fields": {"token": "changed-original-retry-value"},
            }
        )
    )
    with pytest.raises(SecretCommandIdReuseDetected):
        await replay(IMPluginConfig(profiles=(changed_bytes,)).model_dump(mode="json"))
    assert value_reads == 0
    assert runtime.states[context_id] == newer_state
    assert tuple(runtime.commands) == writes
