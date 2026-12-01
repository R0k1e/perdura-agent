from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from helpers.config_service import build_test_config_service
from helpers.instance_state import build_empty_instance_settings
from helpers.runtime_registries import probe_builtin_plugin_registry
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMConnectivityLevel,
    IMConnectivityProof,
    IMProviderSpec,
    IMSetupField,
    IMSetupSessionStartRequest,
    IMSetupSessionState,
)
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.provider import ProviderErrorCode
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.app.config.experiment import ExperimentConfig
from perdura.app.messaging_credential_admission import VerifiedMessagingProfile
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.setup_dashboard_service import IMProfileSnapshot
from perdura.contracts.config.models import (
    ModelEntryPatch,
    ModelSettingsPatch,
)
from perdura.contracts.dashboard.setup import (
    ProviderTestResponse,
    SetupCompletionRequest,
    SetupConfigPatch,
)
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.config.store import ConfigStore
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.setup.gateway_sessions import (
    GatewaySetupConfigurationPort,
    GatewaySetupCoordinator,
    GatewaySetupSessionRegistry,
)
from perdura.infra.setup.provider_testing import ProviderSmokeTester
from perdura.infra.setup.service import SetupService
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.settings import (
    reduce_instance_secret_binding_set,
    reduce_instance_settings_changed,
)
from perdura.kernel.instance.settings_models import (
    ChangeInstanceSettings,
    InstanceSecretBindingSet,
    InstanceSettingsChanged,
    SetInstanceSecretBinding,
)
from perdura.kernel.instance.setup import (
    CHANGE_SETUP_PHASE_NAME,
    ChangeSetupPhase,
    InstanceSetupState,
    SetupConfigurationChanged,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)
from perdura.primitive.setup_phase import SetupPhase
from returns.result import Success


@pytest.mark.anyio
@pytest.mark.parametrize("authenticated", [False, True])
async def test_only_actual_verifier_evidence_reaches_private_setup_writer(
    authenticated,
):
    identity = IMAccountPermissionIdentity(
        principal="public-bot", service="https://fake.example.test"
    )

    async def verify(fields):
        assert fields["token"] == "isolated-verified-input"
        return Success(
            IMConnectivityProof(
                level=IMConnectivityLevel.CREDENTIAL_VALID,
                summary="Isolated provider accepted the request",
                account_identity=identity if authenticated else None,
                authenticated_credential_fields=("token",) if authenticated else (),
            )
        )

    registry = PluginRegistry()
    registry.gateway_providers["isolated"] = IMProviderSpec(
        platform="isolated",
        supported_owner_scopes=frozenset({OwnerScopeKind.INSTANCE}),
        setup_fields=(
            IMSetupField(key="token", label="Token", required=True, secret=True),
        ),
        connect_tool_name="connect",
        connect_description="Connect",
        connect_signature="connect()",
        delivery_policy=DeliveryPolicy(
            timeout_seconds=5, max_attempts=1, backoff_seconds=()
        ),
        verify_connectivity=verify,
    )
    sessions = GatewaySetupSessionRegistry()
    owner = IMProfileOwner.instance()
    configuration = MagicMock(spec=GatewaySetupConfigurationPort)
    configuration.upsert_im_profile = AsyncMock(
        return_value=IMProfileSnapshot(
            owner=owner, platform="isolated", name="main", enabled=True, configured=True
        )
    )
    coordinator = GatewaySetupCoordinator(configuration, registry, sessions)
    initial = await coordinator.start_gateway_session(
        IMSetupSessionStartRequest(
            platform="isolated",
            name="main",
            owner=owner,
            fields={"token": "isolated-verified-input"},
        )
    )
    async for result in coordinator.watch_gateway_session(initial.session_id):
        if result.state is IMSetupSessionState.COMPLETED:
            break
    assert result.state is IMSetupSessionState.COMPLETED
    private_proof = configuration.upsert_im_profile.call_args.kwargs[
        "authenticated_profile"
    ]
    if authenticated:
        assert isinstance(private_proof, VerifiedMessagingProfile)
        assert private_proof.authenticated_credential_fields == ("token",)
        assert private_proof.verified_fields == (("token", "isolated-verified-input"),)
    else:
        assert private_proof is None


class _InstanceActorHarness:
    def __init__(self, phase: SetupPhase = SetupPhase.NOT_STARTED) -> None:
        self.state = InstanceState(
            settings=build_empty_instance_settings(),
            setup=InstanceSetupState(phase=phase),
        )
        self.commands: list[Command] = []
        self.failure: RuntimeError | None = None

    async def ask(
        self,
        input_value: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        del deadline
        await anyio.sleep(0)
        command = input_value
        change = command.data
        if not isinstance(change, ChangeSetupPhase):
            raise TypeError(
                "_InstanceActorHarness.ask: expected ChangeSetupPhase; "
                f"received={type(change).__qualname__}"
            )
        self.commands.append(command)
        if (
            change.expected_instance_position is not None
            and change.expected_instance_position != self.state.log_position
        ):
            raise SetupConfigurationChanged("stale setup configuration")
        failure = self.failure
        if failure is not None:
            raise failure
        position = LogPosition(self.state.log_position + 1)
        self.state = self.state.model_copy(
            update={
                "log_position": position,
                "setup": InstanceSetupState(phase=change.phase),
            }
        )
        return AppendReceipt(
            first_position=position,
            last_position=position,
            message_ids=(change.message_id,),
        )

    def command_time(self) -> OccurredAt:
        return OccurredAt(100.0)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        data = command.data
        if isinstance(data, ChangeInstanceSettings):
            settings = reduce_instance_settings_changed(
                self.state.settings,
                InstanceSettingsChanged(patch=data.patch),
                message_id=data.message_id,
            )
        elif isinstance(data, SetInstanceSecretBinding):
            settings = reduce_instance_secret_binding_set(
                self.state.settings,
                InstanceSecretBindingSet(
                    binding_identity=data.binding_identity,
                    name=data.name,
                    revision=data.secret_revision,
                ),
            )
        else:
            return await self.ask(
                command, deadline=LocalDeadline(anyio.current_time() + 30.0)
            )
        position = LogPosition(self.state.log_position + 1)
        self.state = self.state.model_copy(
            update={"log_position": position, "settings": settings}
        )
        return AppendReceipt(
            first_position=position,
            last_position=position,
            message_ids=(data.message_id,),
        )


class _SetupCommandFactory:
    def __init__(self) -> None:
        self.count = 0

    def __call__(
        self,
        phase: SetupPhase,
        *,
        expected_instance_position: LogPosition | None = None,
    ) -> Command:
        self.count += 1
        return Command(
            command_id=CommandId(f"setup-command-{self.count}"),
            name=CHANGE_SETUP_PHASE_NAME,
            data=ChangeSetupPhase(
                phase=phase,
                expected_instance_position=expected_instance_position,
                message_id=MessageId(f"setup-message-{self.count}"),
                occurred_at=OccurredAt(float(self.count)),
                caused_by=None,
            ),
        )


def _model_patch(
    *,
    api_key: str = "sk-test",
) -> SetupConfigPatch:
    return SetupConfigPatch(
        models=ModelSettingsPatch(
            default_model_id="gpt-5.5",
            models=(
                ModelEntryPatch(
                    model_id="gpt-5.5",
                    model_name="gpt-5.5",
                    protocol="openai",
                    api_base="https://api.openai.com/v1",
                    api_key=api_key,
                ),
            ),
        ),
    )


def _build_service(
    tmp_path: Path,
    actor: _InstanceActorHarness,
) -> tuple[SetupService, ConfigStore]:
    storage = ConfigStore(
        build_instance_paths(
            repo_root=tmp_path,
            instance_dir=tmp_path / ".perdura",
        )
    )
    plugin_registry = probe_builtin_plugin_registry(
        frozenset({PluginSurface.PROVIDER, PluginSurface.IM})
    )
    config_service = build_test_config_service(
        tmp_path,
        plugin_registry=plugin_registry,
        storage=storage,
    )
    backend = SecretOperationBackend(
        tmp_path / "setup-secret-operations.json",
        LocalSecretBackend(tmp_path / "setup-secrets.json"),
    )
    service = SetupService(
        plugin_registry=plugin_registry,
        config_service=config_service,
        inference_config_reader=ExperimentConfig,
        session_registry=GatewaySetupSessionRegistry(),
        instance_state=lambda: actor.state,
        instance_commands=actor,
        settings=SettingsUseCases(backend, config_service),
        settings_runtime=actor,
        plugin_configs=_EmptyPluginConfigs(),
        change_setup_phase_command=_SetupCommandFactory(),
        runtime_operation_timeout_seconds=30.0,
    )
    return service, storage


class _EmptyPluginConfigs:
    def read(self, plugin_name: str, *, owner: IMProfileOwner) -> dict[str, object]:
        del plugin_name, owner
        return {}

    async def read_owner(
        self, plugin_name: str, *, owner: IMProfileOwner
    ) -> dict[str, object]:
        del plugin_name, owner
        return {}

    async def write(
        self,
        plugin_name: str,
        values: dict[str, object],
        idempotency_key: IdempotencyKey,
        *,
        owner: IMProfileOwner,
        lifecycle_operation_id: OperationId | None = None,
        session_id: str | None = None,
        continuation_deadline_at: float | None = None,
        authenticated_profile: VerifiedMessagingProfile | None = None,
    ) -> None:
        del (
            plugin_name,
            values,
            idempotency_key,
            owner,
            lifecycle_operation_id,
            session_id,
            continuation_deadline_at,
            authenticated_profile,
        )


@pytest.mark.anyio
async def test_status_projects_only_actor_owned_instance_setup_phase(
    tmp_path: Path,
) -> None:
    actor = _InstanceActorHarness(SetupPhase.INCOMPLETE)
    service, _storage = _build_service(tmp_path, actor)

    await service.apply_config(_model_patch())

    assert service.status().phase is SetupPhase.INCOMPLETE
    assert actor.commands == []


@pytest.mark.anyio
async def test_apply_config_saves_model_settings_without_completing_setup(
    tmp_path: Path,
) -> None:
    actor = _InstanceActorHarness()
    service, storage = _build_service(tmp_path, actor)

    config = await service.apply_config(_model_patch())

    assert config.models is not None
    assert config.models.default_model_id == "gpt-5.5"
    assert actor.state.settings.default_model_id == "gpt-5.5"
    assert actor.state.settings.models[0].api_key_ref == "PERDURA_MODEL_GPT_5_5_API_KEY"
    assert (
        actor.state.settings.secret_bindings[0].name == "PERDURA_MODEL_GPT_5_5_API_KEY"
    )
    assert storage.read_config() == {}
    assert actor.commands == []
    assert service.status().phase is SetupPhase.NOT_STARTED


@pytest.mark.anyio
async def test_apply_config_leaves_an_already_complete_phase_unchanged(
    tmp_path: Path,
) -> None:
    actor = _InstanceActorHarness(SetupPhase.COMPLETE)
    service, _storage = _build_service(tmp_path, actor)

    await service.apply_config(_model_patch())

    assert actor.commands == []
    assert service.status().phase is SetupPhase.COMPLETE


@pytest.mark.anyio
async def test_apply_config_persists_models_without_a_setup_phase_command(
    tmp_path: Path,
) -> None:
    actor = _InstanceActorHarness()
    service, storage = _build_service(tmp_path, actor)

    await service.apply_config(_model_patch())

    assert actor.state.settings.default_model_id == "gpt-5.5"
    assert storage.read_config() == {}
    assert service.status().phase is SetupPhase.NOT_STARTED
    assert actor.commands == []


@pytest.mark.anyio
async def test_apply_config_serializes_equal_concurrent_saves(
    tmp_path: Path,
) -> None:
    actor = _InstanceActorHarness()
    service, _storage = _build_service(tmp_path, actor)

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(service.apply_config, _model_patch())
        task_group.start_soon(service.apply_config, _model_patch())

    assert actor.commands == []
    assert service.status().phase is SetupPhase.NOT_STARTED


@pytest.mark.anyio
async def test_complete_commits_only_after_saved_default_probe_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = _InstanceActorHarness()
    service, _storage = _build_service(tmp_path, actor)
    await service.apply_config(_model_patch())
    tested_position = actor.state.log_position

    class SuccessfulProbe:
        async def test_saved_default_model(
            self, *args: object, **kwargs: object
        ) -> ProviderTestResponse:
            del args, kwargs
            return ProviderTestResponse(
                ok=True,
                protocol="openai",
                model="gpt-5.5",
                message="Inference smoke test succeeded.",
            )

    monkeypatch.setattr(
        ProviderSmokeTester,
        "test_saved_default_model",
        SuccessfulProbe.test_saved_default_model,
    )

    result = await service.complete(SetupCompletionRequest())

    assert result.completed is True
    assert result.phase is SetupPhase.COMPLETE
    assert actor.commands[-1].data.expected_instance_position == tested_position


@pytest.mark.anyio
async def test_failed_default_probe_leaves_setup_incomplete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = _InstanceActorHarness()
    service, _storage = _build_service(tmp_path, actor)
    await service.apply_config(_model_patch())

    class FailedProbe:
        async def test_saved_default_model(
            self, *args: object, **kwargs: object
        ) -> ProviderTestResponse:
            del args, kwargs
            return ProviderTestResponse(
                ok=False,
                protocol="openai",
                model="gpt-5.5",
                message="The saved default model could not complete an inference check.",
                error_code=ProviderErrorCode.AUTHENTICATION_FAILED,
            )

    monkeypatch.setattr(
        ProviderSmokeTester,
        "test_saved_default_model",
        FailedProbe.test_saved_default_model,
    )

    result = await service.complete(SetupCompletionRequest())

    assert result.completed is False
    assert result.model_test is not None
    assert result.model_test.error_code is ProviderErrorCode.AUTHENTICATION_FAILED
    assert service.status().phase is SetupPhase.NOT_STARTED
    assert actor.commands == []


@pytest.mark.anyio
async def test_default_probe_rejects_a_settings_change_before_phase_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = _InstanceActorHarness()
    service, _storage = _build_service(tmp_path, actor)
    await service.apply_config(_model_patch())

    class StaleProbe:
        async def test_saved_default_model(
            self, *args: object, **kwargs: object
        ) -> ProviderTestResponse:
            del args, kwargs
            actor.state = actor.state.model_copy(
                update={"log_position": LogPosition(actor.state.log_position + 1)}
            )
            return ProviderTestResponse(
                ok=True,
                protocol="openai",
                model="gpt-5.5",
                message="Inference smoke test succeeded.",
            )

    monkeypatch.setattr(
        ProviderSmokeTester,
        "test_saved_default_model",
        StaleProbe.test_saved_default_model,
    )

    with pytest.raises(SetupConfigurationChanged, match="changed while"):
        await service.complete(SetupCompletionRequest())

    assert service.status().phase is SetupPhase.NOT_STARTED
    assert actor.commands == []


@pytest.mark.anyio
async def test_apply_config_noop_does_not_emit_phase_command(tmp_path: Path) -> None:
    actor = _InstanceActorHarness()
    service, _storage = _build_service(tmp_path, actor)

    await service.apply_config(SetupConfigPatch())

    assert actor.commands == []
    assert service.status().phase is SetupPhase.NOT_STARTED
