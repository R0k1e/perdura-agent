from __future__ import annotations

from pathlib import Path

import pytest
from helpers.config_service import build_test_config_service
from helpers.context_plugin_services import _call, _harness
from helpers.instance_state import build_empty_instance_state
from helpers.runtime_registries import (
    build_test_provider_registry,
    probe_builtin_plugin_registry,
)
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.config.scoped_settings import (
    ScopedModelsSettingsPatch,
    ScopedProfileSettingsPatch,
    ScopedSettingsPatch,
)
from perdura.app.config.sections.execution import ExecutionSettingsPatch
from perdura.app.config.service import ConfigService
from perdura.app.context_settings_use_cases import (
    ContextSecretDecisionRequest,
    ContextSettingsPatchRequest,
    ContextSettingsUseCases,
)
from perdura.app.execution.sandbox_capability import DANGEROUS_SANDBOX_CAPABILITY
from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretBindingOwnerKind,
    SecretOperationState,
)
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.config.models import ModelEntryPatch
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.kernel.context.security_commands import ChangeContextSecret
from perdura.kernel.context.settings_commands import ChangeContextSettings
from perdura.kernel.execution.profile_config import RetryConfig
from perdura.kernel.instance.settings import (
    decide_instance_secret_binding_removal,
    decide_instance_secret_binding_set,
    reduce_instance_secret_binding_removed,
    reduce_instance_secret_binding_set,
    reduce_instance_settings_changed,
)
from perdura.kernel.instance.settings_models import (
    ChangeInstanceSettings,
    InstanceSettingField,
    InstanceSettingsChanged,
    RemoveInstanceSecretBinding,
    SetInstanceSecretBinding,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    OccurredAt,
    PrincipalId,
    RequestId,
    RunId,
    SecretName,
)
from returns.result import Failure, Success


class _Runtime:
    def __init__(self) -> None:
        self.instance_commands: list[Command] = []
        self.state = build_empty_instance_state()

    def command_time(self) -> OccurredAt:
        return OccurredAt(10.0)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.instance_commands.append(command)
        if isinstance(command.data, ChangeInstanceSettings):
            settings = reduce_instance_settings_changed(
                self.state.settings,
                InstanceSettingsChanged(patch=command.data.patch),
                message_id=command.data.message_id,
            )
        elif isinstance(command.data, SetInstanceSecretBinding):
            settings = reduce_instance_secret_binding_set(
                self.state.settings,
                decide_instance_secret_binding_set(command.data, self.state.settings),
            )
        elif isinstance(command.data, RemoveInstanceSecretBinding):
            settings = reduce_instance_secret_binding_removed(
                self.state.settings,
                decide_instance_secret_binding_removal(
                    command.data, self.state.settings
                ),
            )
        else:
            raise TypeError(
                "_Runtime.submit_instance: unexpected command data="
                f"{type(command.data)!r}"
            )
        self.state = self.state.model_copy(update={"settings": settings})
        return AppendReceipt(
            first_position=LogPosition(len(self.instance_commands)),
            last_position=LogPosition(len(self.instance_commands)),
            message_ids=(command.data.message_id,),
        )


def _backend(tmp_path: Path) -> SecretOperationBackend:
    return SecretOperationBackend(
        tmp_path / "operations.json",
        LocalSecretBackend(tmp_path / "secrets.json"),
    )


def test_execution_settings_patch_names_the_replacement_for_code_context_limit() -> (
    None
):
    """SETTINGS-MIGRATION-001: a stale client naming the removed setting sees a
    diagnostic naming its replacement, not an opaque 'extra field' rejection."""
    with pytest.raises(
        ValueError,
    ):
        ExecutionSettingsPatch.model_validate({"code_context_limit": 32_000})


def _config(tmp_path: Path) -> ConfigService:
    registry = probe_builtin_plugin_registry(frozenset({PluginSurface.CONFIG}))
    registry.provider_registry = build_test_provider_registry()
    return build_test_config_service(tmp_path, plugin_registry=registry)


@pytest.mark.parametrize("owner", ["parent", "leaf"])
async def test_context_secret_commits_only_opaque_revision_and_retries_idempotently(
    tmp_path: Path,
    owner: str,
) -> None:
    _plugins, runtime, backend, _materializer = _harness(tmp_path)
    config = _config(tmp_path)
    service = ContextSettingsUseCases(
        runtime, config, settings=SettingsUseCases(backend, config)
    )
    context_id = ContextId(owner)
    request = ContextSecretDecisionRequest(
        expected_revision=runtime.states[context_id].record.revision,
        decision=SecretLocalDecision.BIND,
        value="never-in-message",
    )
    call = _call("context-secret")
    first = await service.decide_secret(
        call, context_id, SecretName("API_KEY"), request
    )
    assert not isinstance(first, Failure)
    (command,) = runtime.commands
    assert isinstance(command.data, ChangeContextSecret)
    binding = command.data.binding
    assert binding is not None
    secret_plaintext = (
        request.value.get_secret_value() if request.value is not None else ""
    )
    assert secret_plaintext not in command.model_dump_json()
    receipt = backend.receipt(command.command_id)
    assert receipt is not None
    assert receipt.state is SecretOperationState.FINALIZED
    assert receipt.revision == binding.revision
    assert (
        backend.resolve(
            SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.CONTEXT,
                owner_id=owner,
                name="API_KEY",
            ),
            binding.revision,
        )
        == secret_plaintext
    )
    second = await service.decide_secret(
        call, context_id, SecretName("API_KEY"), request
    )
    assert not isinstance(second, Failure)
    assert second.unwrap() == first.unwrap()
    assert runtime.commands == [command]
    assert backend.receipt(command.command_id) == receipt
    assert runtime.states[context_id].record.revision == request.expected_revision + 1


@pytest.mark.parametrize(
    ("closed_owner", "owner"),
    [("parent", "parent"), ("parent", "leaf"), ("leaf", "leaf")],
)
@pytest.mark.parametrize("operation", ["settings", "secret"])
async def test_closed_context_settings_and_secrets_reject_before_any_write(
    tmp_path: Path,
    closed_owner: str,
    owner: str,
    operation: str,
) -> None:
    _plugins, runtime, backend, _materializer = _harness(tmp_path)
    context_id = ContextId(owner)
    state = runtime.states[context_id]
    closed_id = ContextId(closed_owner)
    closed_state = runtime.states[closed_id]
    runtime.states[closed_id] = closed_state.model_copy(
        update={
            "record": closed_state.record.model_copy(
                update={"lifecycle": ContextLifecycle.CLOSED}
            )
        }
    )
    config = _config(tmp_path)
    service = ContextSettingsUseCases(
        runtime, config, settings=SettingsUseCases(backend, config)
    )
    before = {path: path.read_bytes() for path in tmp_path.iterdir() if path.is_file()}
    if operation == "settings":
        result = await service.patch(
            _call(),
            context_id,
            ContextSettingsPatchRequest(
                expected_revision=state.record.revision,
                patch=ScopedSettingsPatch(
                    profile=ScopedProfileSettingsPatch(user_timezone="UTC")
                ),
            ),
        )
    else:
        result = await service.decide_secret(
            _call(),
            context_id,
            SecretName("API_KEY"),
            ContextSecretDecisionRequest(
                expected_revision=state.record.revision,
                decision=SecretLocalDecision.BIND,
                value="must-not-persist",
            ),
        )
    assert isinstance(result, Failure)
    assert runtime.commands == []
    assert {
        path: path.read_bytes() for path in tmp_path.iterdir() if path.is_file()
    } == before
    assert runtime.states[context_id].record.revision == state.record.revision


@pytest.mark.parametrize(
    ("closed_owner", "owner"),
    [("parent", "parent"), ("parent", "leaf"), ("leaf", "leaf")],
)
async def test_closed_context_settings_read_remains_available(
    tmp_path: Path, closed_owner: str, owner: str
) -> None:
    _plugins, runtime, backend, _materializer = _harness(tmp_path)
    context_id = ContextId(owner)
    state = runtime.states[context_id]
    closed_id = ContextId(closed_owner)
    closed_state = runtime.states[closed_id]
    runtime.states[closed_id] = closed_state.model_copy(
        update={
            "record": closed_state.record.model_copy(
                update={"lifecycle": ContextLifecycle.CLOSED}
            )
        }
    )
    config = _config(tmp_path)
    service = ContextSettingsUseCases(
        runtime, config, settings=SettingsUseCases(backend, config)
    )
    result = await service.read(_call().call, context_id)
    assert not isinstance(result, Failure)
    document = result.unwrap()
    assert document.scope is OwnerScopeKind.CONTEXT
    assert document.context_id == context_id
    assert document.revision == state.record.revision
    assert document.read_only
    assert all(not field.editable for field in document.fields)
    assert runtime.commands == []


async def test_run_settings_read_retains_frozen_lineage_after_live_edit(
    tmp_path: Path,
) -> None:
    _plugins, runtime, backend, _materializer = _harness(tmp_path, agent=True)
    config = _config(tmp_path)
    service = ContextSettingsUseCases(
        runtime, config, settings=SettingsUseCases(backend, config)
    )
    context_id = ContextId("leaf")
    frozen_before = await service.read(_call().call, context_id, RunId("agent"))
    assert not isinstance(frozen_before, Failure)
    patched = await service.patch(
        _call("change-live"),
        context_id,
        ContextSettingsPatchRequest(
            expected_revision=runtime.states[context_id].record.revision,
            patch=ScopedSettingsPatch(
                profile=ScopedProfileSettingsPatch(user_timezone="Asia/Tokyo")
            ),
        ),
    )
    assert not isinstance(patched, Failure)
    live = patched.unwrap()
    timezone = next(
        field for field in live.fields if field.key == "profile.user_timezone"
    )
    assert timezone.effective_value == "Asia/Tokyo"
    assert timezone.origin == live.lineage[-1]
    assert timezone.origin.revision == live.revision
    frozen_after = await service.read(_call().call, context_id, RunId("agent"))
    assert not isinstance(frozen_after, Failure)
    assert frozen_after.unwrap() == frozen_before.unwrap()
    assert frozen_after.unwrap().read_only
    assert all(not field.editable for field in frozen_after.unwrap().fields)


async def test_global_patch_commits_models_and_execution_only_as_instance_messages(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    runtime = _Runtime()
    config = _config(tmp_path)
    use_cases = SettingsUseCases(backend, config)

    document = await use_cases.patch_instance_and_read(
        runtime,
        config,
        ScopedSettingsPatch(
            models=ScopedModelsSettingsPatch(
                default_model_id="router",
                models=(
                    ModelEntryPatch(
                        model_id="router",
                        model_name="openai/gpt-5",
                        protocol="openai",
                        api_key="secret-value",
                    ),
                ),
            ),
            execution=ExecutionSettingsPatch(seed=7, observation_window=25),
        ),
        IdempotencyKey("global-settings-1"),
    )

    assert len(runtime.instance_commands) == 2
    secret_command, settings_command = runtime.instance_commands
    assert isinstance(secret_command.data, SetInstanceSecretBinding)
    assert isinstance(settings_command.data, ChangeInstanceSettings)
    _value_to_redact_1 = "secret-value"
    assert _value_to_redact_1 not in secret_command.model_dump_json()
    _value_to_redact_2 = "secret-value"
    assert _value_to_redact_2 not in settings_command.model_dump_json()
    assert runtime.state.settings.default_model_id == "router"
    assert runtime.state.settings.seed == 7
    assert runtime.state.settings.observation_window == 25
    assert runtime.state.settings.models[0].api_key_ref == secret_command.data.name
    assert config.storage.read_config() == {}
    model_field = next(
        field for field in document.fields if field.key == "models.models"
    )
    assert model_field.effective_value == [
        {
            "model_id": "router",
            "model_name": "openai/gpt-5",
            "protocol": "openai",
            "input_price_per_1m": 0.0,
            "output_price_per_1m": 0.0,
            "context_window": 128_000,
            "api_base": "",
            "api_key_ref": "PERDURA_MODEL_ROUTER_API_KEY",
            "args": {},
            "stream": True,
            "reasoning_effort": None,
            "supports_image_input": None,
            "supports_pdf_input": None,
            "supports_audio_input": None,
            "supports_video_input": None,
        }
    ]


async def test_global_timezone_null_resets_explicit_ownership(tmp_path: Path) -> None:
    runtime = _Runtime()
    runtime.state = runtime.state.model_copy(
        update={
            "settings": runtime.state.settings.model_copy(
                update={
                    "user_timezone": "Asia/Shanghai",
                    "explicit_fields": (InstanceSettingField.USER_TIMEZONE,),
                }
            )
        }
    )
    config = _config(tmp_path)
    use_cases = SettingsUseCases(_backend(tmp_path), config)

    document = await use_cases.patch_instance_and_read(
        runtime,
        config,
        ScopedSettingsPatch(profile=ScopedProfileSettingsPatch(user_timezone=None)),
        IdempotencyKey("global-timezone-reset"),
    )

    assert len(runtime.instance_commands) == 1
    command = runtime.instance_commands[0]
    assert isinstance(command.data, ChangeInstanceSettings)
    assert command.data.patch.reset_fields == (InstanceSettingField.USER_TIMEZONE,)
    assert runtime.state.settings.user_timezone is None
    assert (
        InstanceSettingField.USER_TIMEZONE not in runtime.state.settings.explicit_fields
    )
    timezone_field = next(
        field for field in document.fields if field.key == "profile.user_timezone"
    )
    assert timezone_field.local_value is None
    assert timezone_field.inherited_from.value == "builtin"


async def test_global_patch_is_idempotent_and_preserves_existing_model_secret_ref(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    runtime = _Runtime()
    config = _config(tmp_path)
    use_cases = SettingsUseCases(backend, config)
    first_patch = ScopedSettingsPatch(
        models=ScopedModelsSettingsPatch(
            default_model_id="router",
            models=(
                ModelEntryPatch(
                    model_id="router",
                    model_name="openai/gpt-5",
                    protocol="openai",
                    api_key="secret-value",
                ),
            ),
        )
    )
    await use_cases.patch_instance_and_read(
        runtime,
        config,
        first_patch,
        IdempotencyKey("global-settings-create"),
    )
    first_commands = tuple(runtime.instance_commands)
    first_state = runtime.state
    secret_command = first_commands[0]
    first_receipt = backend.receipt(secret_command.command_id)
    await use_cases.patch_instance_and_read(
        runtime,
        config,
        first_patch,
        IdempotencyKey("global-settings-create"),
    )
    assert tuple(runtime.instance_commands[2:]) == first_commands
    assert runtime.state == first_state
    assert backend.receipt(secret_command.command_id) == first_receipt
    original_reference = runtime.state.settings.models[0].api_key_ref

    await use_cases.patch_instance_and_read(
        runtime,
        config,
        ScopedSettingsPatch(
            models=ScopedModelsSettingsPatch(
                models=(
                    ModelEntryPatch(
                        model_id="router",
                        model_name="openai/gpt-5.1",
                        protocol="openai",
                    ),
                )
            )
        ),
        IdempotencyKey("global-settings-update"),
    )

    assert original_reference is not None
    assert runtime.state.settings.models[0].api_key_ref == original_reference
    assert runtime.state.settings.models[0].model_name == "openai/gpt-5.1"
    assert config.storage.read_config() == {}


# Every Instance setting the global Settings surface offers, paired with a value
# a Dashboard row can produce for it. `models` is absent on purpose: the model
# registry is edited as a whole list and has no clear affordance, and its write
# path is covered above.
_INSTANCE_SETTINGS_ROWS: tuple[tuple[InstanceSettingField, object], ...] = (
    (InstanceSettingField.USER_TIMEZONE, "Asia/Shanghai"),
    (InstanceSettingField.DEFAULT_MODEL_ID, "router"),
    (InstanceSettingField.TEMPERATURE, 0.5),
    (InstanceSettingField.SEED, 7),
    (InstanceSettingField.CONTEXT_BUDGET_MEASURED_FACTOR, 0.9),
    (InstanceSettingField.CONTEXT_BUDGET_ESTIMATED_FACTOR, 0.85),
    (InstanceSettingField.CODE_CONTEXT_KEEP_STEPS, 4),
    (InstanceSettingField.OBSERVATION_WINDOW, 6),
    (InstanceSettingField.RETRY, RetryConfig(max_attempts=4)),
    (InstanceSettingField.SANDBOX, SandboxMode.FULL_ACCESS),
    (InstanceSettingField.APPROVAL, ApprovalPolicy.NEVER),
    (InstanceSettingField.NETWORK, False),
)

_PROFILE_ROW_FIELDS = frozenset({InstanceSettingField.USER_TIMEZONE})
_MODELS_ROW_FIELDS = frozenset({InstanceSettingField.DEFAULT_MODEL_ID})


def _instance_patch_for(
    field: InstanceSettingField,
    value: object,
) -> ScopedSettingsPatch:
    if field in _PROFILE_ROW_FIELDS:
        return ScopedSettingsPatch(
            profile=ScopedProfileSettingsPatch.model_validate({field.value: value})
        )
    if field in _MODELS_ROW_FIELDS:
        return ScopedSettingsPatch(
            models=ScopedModelsSettingsPatch.model_validate({field.value: value})
        )
    return ScopedSettingsPatch(
        execution=ExecutionSettingsPatch.model_validate({field.value: value})
    )


@pytest.mark.parametrize(
    ("field", "value"),
    _INSTANCE_SETTINGS_ROWS,
    ids=[field.value for field, _ in _INSTANCE_SETTINGS_ROWS],
)
async def test_every_global_row_can_be_set_and_then_cleared(
    field: InstanceSettingField,
    value: object,
    tmp_path: Path,
) -> None:
    runtime = _Runtime()
    config = _config(tmp_path)
    use_cases = SettingsUseCases(_backend(tmp_path), config)

    await use_cases.patch_instance_and_read(
        runtime,
        config,
        _instance_patch_for(field, value),
        IdempotencyKey(f"global-set-{field.value}"),
    )

    assert len(runtime.instance_commands) == 1, (
        f"setting {field.value} must reach the Instance; "
        f"commands={runtime.instance_commands!r}"
    )
    set_command = runtime.instance_commands[0]
    assert isinstance(set_command.data, ChangeInstanceSettings)
    assert field.value in set_command.data.patch.model_fields_set
    assert field in runtime.state.settings.explicit_fields

    document = await use_cases.patch_instance_and_read(
        runtime,
        config,
        _instance_patch_for(field, None),
        IdempotencyKey(f"global-clear-{field.value}"),
    )

    assert len(runtime.instance_commands) == 2, (
        f"clearing {field.value} must reach the Instance; "
        f"commands={runtime.instance_commands!r}"
    )
    clear_command = runtime.instance_commands[1]
    assert isinstance(clear_command.data, ChangeInstanceSettings)
    released = {field}
    assert set(clear_command.data.patch.reset_fields) == released
    assert released.isdisjoint(runtime.state.settings.explicit_fields)
    assert document.scope is OwnerScopeKind.INSTANCE


async def test_a_global_patch_that_declares_nothing_changes_nothing(
    tmp_path: Path,
) -> None:
    runtime = _Runtime()
    config = _config(tmp_path)
    use_cases = SettingsUseCases(_backend(tmp_path), config)

    await use_cases.patch_instance_and_read(
        runtime,
        config,
        ScopedSettingsPatch(),
        IdempotencyKey("global-empty"),
    )

    assert runtime.instance_commands == []


def _policy_context(
    source_plane: BoundarySourcePlane,
    *,
    authenticated: bool = True,
    dangerous: bool = False,
) -> MutationCallContext:
    return MutationCallContext(
        call=BoundaryCallContext(
            request_id=RequestId("policy-request"),
            principal_id=PrincipalId("operator") if authenticated else None,
            capabilities=frozenset({DANGEROUS_SANDBOX_CAPABILITY})
            if dangerous
            else frozenset(),
            source_plane=source_plane,
            trace_context=BoundaryTraceContext(),
        ),
        idempotency_key=IdempotencyKey("policy-request"),
    )


async def test_full_access_does_not_require_the_dangerous_capability(
    tmp_path: Path,
) -> None:
    runtime = _Runtime()
    result = await SettingsUseCases(
        _backend(tmp_path), _config(tmp_path)
    ).dashboard_patch_instance(
        _policy_context(BoundarySourcePlane.DASHBOARD, dangerous=False),
        runtime,
        ScopedSettingsPatch(
            execution=ExecutionSettingsPatch(sandbox=SandboxMode.FULL_ACCESS)
        ),
    )
    assert isinstance(result, Success)
    assert runtime.state.settings.sandbox is SandboxMode.FULL_ACCESS


async def test_revoking_always_allow_replaces_the_stored_list(tmp_path: Path) -> None:
    kept = AlwaysAllowEntry(kind=EscalationKind.NETWORK, target="example.com")
    dropped = AlwaysAllowEntry(kind=EscalationKind.SHELL_EXTERNAL, target="*")
    runtime = _Runtime()
    runtime.state = runtime.state.model_copy(
        update={
            "settings": runtime.state.settings.model_copy(
                update={"always_allow": (kept, dropped)}
            )
        }
    )
    result = await SettingsUseCases(
        _backend(tmp_path), _config(tmp_path)
    ).dashboard_patch_instance(
        _policy_context(BoundarySourcePlane.DASHBOARD),
        runtime,
        ScopedSettingsPatch(execution=ExecutionSettingsPatch(always_allow=(kept,))),
    )
    assert isinstance(result, Success)
    assert runtime.state.settings.always_allow == (kept,)


def test_a_settings_patch_carrying_the_deleted_confirmation_field_is_refused() -> None:
    with pytest.raises(ValueError, match="confirm_dangerous_skip"):
        ScopedSettingsPatch.model_validate(
            {
                "execution": {"sandbox_mode": "dangerous_skip"},
                "confirm_dangerous_skip": True,
            }
        )


async def test_context_settings_reset_releases_only_named_declaration_and_origin(
    tmp_path: Path,
) -> None:
    _plugins, runtime, backend, _materializer = _harness(tmp_path)
    config = _config(tmp_path)
    service = ContextSettingsUseCases(
        runtime, config, settings=SettingsUseCases(backend, config)
    )
    parent = ContextId("parent")
    leaf = ContextId("leaf")
    parent_result = await service.patch(
        _call("parent-timezone"),
        parent,
        ContextSettingsPatchRequest(
            expected_revision=runtime.states[parent].record.revision,
            patch=ScopedSettingsPatch(
                profile=ScopedProfileSettingsPatch(user_timezone="Asia/Tokyo")
            ),
        ),
    )
    assert not isinstance(parent_result, Failure)
    leaf_result = await service.patch(
        _call("leaf-settings"),
        leaf,
        ContextSettingsPatchRequest(
            expected_revision=runtime.states[leaf].record.revision,
            patch=ScopedSettingsPatch(
                profile=ScopedProfileSettingsPatch(user_timezone="Europe/Paris"),
            ),
        ),
    )
    assert not isinstance(leaf_result, Failure)
    released = await service.patch(
        _call("leaf-reset"),
        leaf,
        ContextSettingsPatchRequest(
            expected_revision=runtime.states[leaf].record.revision,
            patch=ScopedSettingsPatch(
                profile=ScopedProfileSettingsPatch(user_timezone=None)
            ),
        ),
    )
    assert not isinstance(released, Failure)
    document = released.unwrap()
    fields = {field.key: field for field in document.fields}
    timezone = fields["profile.user_timezone"]
    assert timezone.local_value is None
    assert timezone.effective_value == "Asia/Tokyo"
    assert timezone.origin == document.lineage[0]
    assert timezone.origin.revision == parent_result.unwrap().revision
    settings = runtime.states[leaf].record.declarations.settings
    assert settings.user_timezone is None
    command = runtime.commands[-1]
    assert isinstance(command.data, ChangeContextSettings)
    assert command.data.fields == ("user_timezone",)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "remove_decision", [SecretLocalDecision.INHERIT, SecretLocalDecision.DISABLE]
)
async def test_context_secret_binding_lifetime_rotates_and_recreates_through_its_writer(
    tmp_path: Path, remove_decision: SecretLocalDecision
) -> None:
    _plugins, runtime, backend, materializer = _harness(tmp_path)
    config = build_test_config_service(
        tmp_path,
        secret_backend=backend,
        instance_state=lambda: runtime.state,
        plugin_registry=materializer.registry,
    )
    service = ContextSettingsUseCases(
        runtime, config, settings=SettingsUseCases(backend, config)
    )
    owner = ContextId("parent")

    async def change(decision, key, value=None):
        state = runtime.states[owner]
        result = await service.decide_secret(
            _call(key),
            owner,
            SecretName("api"),
            ContextSecretDecisionRequest(
                expected_revision=state.record.revision, decision=decision, value=value
            ),
        )
        assert isinstance(result, Success), result
        return next(
            (
                binding
                for binding in runtime.states[owner].record.declarations.secret_bindings
                if binding.name == "api"
            ),
            None,
        )

    original = await change(
        SecretLocalDecision.BIND, "create-binding", "test-only-original"
    )
    rotated = await change(
        SecretLocalDecision.BIND, "rotate-binding", "test-only-rotated"
    )
    assert original is not None and rotated is not None
    assert rotated.binding_identity == original.binding_identity
    assert rotated.revision != original.revision
    assert await change(remove_decision, "remove-binding") is None
    recreated = await change(
        SecretLocalDecision.BIND, "recreate-binding", "test-only-new-lifetime"
    )
    assert recreated is not None
    assert recreated.binding_identity != original.binding_identity


@pytest.mark.anyio
async def test_instance_secret_binding_lifetime_rotates_and_recreates_through_its_writer(
    tmp_path: Path,
) -> None:
    runtime = _Runtime()
    service = SettingsUseCases(_backend(tmp_path), _config(tmp_path))
    await service.write_instance_secret(
        runtime, "api", "test-only-original", IdempotencyKey("create-binding")
    )
    original = runtime.state.settings.secret_bindings[0]
    await service.write_instance_secret(
        runtime, "api", "test-only-rotated", IdempotencyKey("rotate-binding")
    )
    rotated = runtime.state.settings.secret_bindings[0]
    assert rotated.binding_identity == original.binding_identity
    assert rotated.revision != original.revision
    await service.remove_instance_secret(
        runtime, "api", IdempotencyKey("remove-binding")
    )
    assert runtime.state.settings.secret_bindings == ()
    await service.write_instance_secret(
        runtime, "api", "test-only-recreated", IdempotencyKey("recreate-binding")
    )
    assert (
        runtime.state.settings.secret_bindings[0].binding_identity
        != original.binding_identity
    )
