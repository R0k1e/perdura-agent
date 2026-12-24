from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from time import time
from typing import Protocol

import anyio
from perdura.abi.plugin.email_credentials import (
    MICROSOFT_SIGN_IN_FIELD,
    MICROSOFT_SIGN_IN_KIND,
)
from perdura.abi.plugin.gateway import (
    IMSetupContract,
    IMSetupSessionStartRequest,
    IMSetupSessionStatus,
    gateway_profile_id,
)
from perdura.abi.plugin.gateway_catalog import get_im_setup_contract
from perdura.abi.plugin.im_presence import IMConnectionPresence
from perdura.abi.plugin.im_profile import (
    IMPluginConfig,
    IMPluginProfileConfig,
    IMProfileUpsertRequest,
    missing_required_im_fields,
    required_im_field_keys,
)
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.app.application_boundary import MutationCallContext
from perdura.app.config.experiment import ExperimentConfig
from perdura.app.config.scoped_settings import (
    ScopedModelsSettingsPatch,
    ScopedSettingsPatch,
)
from perdura.app.config.service import ConfigService
from perdura.app.gateway_session_use_cases import (
    BackendGatewayCommandAccess,
    GatewayProfileActivationPort,
    GatewaySessionUseCases,
)
from perdura.app.messaging_credential_admission import VerifiedMessagingProfile
from perdura.app.operator_im_setup import OperatorIMSetupAdmission
from perdura.app.plugin.configuration import plugin_credential_secret_name
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.settings_use_cases import InstanceSettingsRuntime, SettingsUseCases
from perdura.app.setup_dashboard_service import IMPresenceSource, IMProfileSnapshot
from perdura.contracts.config.models import (
    ModelSettingsPatch,
    ModelSettingsView,
)
from perdura.contracts.dashboard.plugins import IMSetupRequest, IMTestResponse
from perdura.contracts.dashboard.setup import (
    DashboardSetupStatusView,
    ProviderTestRequest,
    ProviderTestResponse,
    SetupCompletionRequest,
    SetupCompletionView,
    SetupConfigPatch,
    SetupConfigView,
)
from perdura.infra.setup.gateway_sessions import (
    GatewaySetupCoordinator,
    GatewaySetupSessionRegistry,
)
from perdura.infra.setup.provider_testing import ProviderSmokeTester
from perdura.kernel.actor.ref import ActorRef
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.instance.setup import SetupConfigurationChanged
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import LogPosition, OccurredAt, OperationId
from perdura.primitive.setup_phase import SetupPhase


@dataclass(frozen=True)
class _GatewayCommandAccess(BackendGatewayCommandAccess):
    """Bridge `SetupService`'s instance references to `BackendGatewayCommandAccess`.

    `GatewaySessionUseCases` is the single kernel authority for gateway
    profile/session commands; this adapter lets `SetupService` reuse it
    without duplicating command submission.
    """

    instance_state: Callable[[], InstanceRows]
    instance_commands: ActorRef[Command, AppendReceipt]
    runtime_operation_timeout_seconds: float

    @property
    def state(self) -> InstanceRows:
        return self.instance_state()

    def command_time(self) -> OccurredAt:
        return OccurredAt(time())

    async def submit_instance(self, command: Command) -> AppendReceipt:
        return await self.instance_commands.ask(
            command,
            deadline=create_local_deadline(self.runtime_operation_timeout_seconds),
        )


class SetupPluginConfigPort(Protocol):
    def read(
        self,
        plugin_name: str,
        *,
        owner: IMProfileOwner,
    ) -> dict[str, object]: ...

    async def read_owner(
        self,
        plugin_name: str,
        *,
        owner: IMProfileOwner,
    ) -> dict[str, object]: ...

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
        operator_admission: OperatorIMSetupAdmission | None = None,
    ) -> None: ...

    async def admit_operator_setup(
        self,
        call: MutationCallContext,
        request: IMSetupSessionStartRequest,
        session_id: str,
        deadline_at: float,
    ) -> OperatorIMSetupAdmission: ...


class SetupService:
    """Own setup writes while projecting phase from InstanceActor state."""

    def __init__(
        self,
        *,
        plugin_registry: PluginRegistry,
        config_service: ConfigService,
        inference_config_reader: Callable[[], ExperimentConfig],
        session_registry: GatewaySetupSessionRegistry,
        instance_state: Callable[[], InstanceRows],
        instance_commands: ActorRef[Command, AppendReceipt],
        settings: SettingsUseCases,
        settings_runtime: InstanceSettingsRuntime,
        plugin_configs: SetupPluginConfigPort,
        change_setup_phase_command: Callable[..., Command],
        runtime_operation_timeout_seconds: float,
    ) -> None:
        self._plugin_registry = plugin_registry
        self._config_service = config_service
        self._platform_order = session_registry.platform_order
        self._instance_state = instance_state
        self._instance_commands = instance_commands
        self._settings = settings
        self._settings_runtime = settings_runtime
        self._plugin_configs = plugin_configs
        self._change_setup_phase_command = change_setup_phase_command
        self._runtime_operation_timeout_seconds = runtime_operation_timeout_seconds
        self._apply_lock = anyio.Lock()
        self._im_presence: IMPresenceSource | None = None
        self._gateway_coordinator = GatewaySetupCoordinator(
            self,
            plugin_registry,
            session_registry,
        )
        self._provider_smoke_tester = ProviderSmokeTester(
            plugin_registry=plugin_registry,
            inference_config_reader=inference_config_reader,
            read_secret_values=self.read_secret_values,
        )

    @property
    def plugin_registry(self) -> PluginRegistry:
        return self._plugin_registry

    @property
    def config_service(self) -> ConfigService:
        return self._config_service

    @property
    def instance_dir(self) -> Path:
        return self._config_service.instance_dir

    def status(self) -> DashboardSetupStatusView:
        return DashboardSetupStatusView(phase=self._instance_state().setup.phase)

    def im_contracts(self) -> tuple[IMSetupContract, ...]:
        return self._gateway_coordinator.gateway_contracts()

    async def start_gateway_session(
        self,
        request: IMSetupSessionStartRequest,
        *,
        owner_private_root: Path | None = None,
        operator_call: MutationCallContext | None = None,
    ) -> IMSetupSessionStatus:
        return await self._gateway_coordinator.start_gateway_session(
            request,
            owner_private_root=owner_private_root,
            operator_call=operator_call,
        )

    async def admit_operator_setup(
        self,
        call: MutationCallContext,
        request: IMSetupSessionStartRequest,
        session_id: str,
        deadline_at: float,
    ) -> OperatorIMSetupAdmission:
        return await self._plugin_configs.admit_operator_setup(
            call, request, session_id, deadline_at
        )

    async def reserve_setup_session(
        self,
        request: IMSetupSessionStartRequest,
        *,
        owner_private_root: Path | None = None,
    ) -> IMSetupSessionStatus:
        return await self._gateway_coordinator.reserve_setup_session(
            request,
            owner_private_root=owner_private_root,
        )

    async def start_setup_session(
        self,
        session_id: str,
        lifecycle_operation_id: OperationId,
    ) -> IMSetupSessionStatus:
        return await self._gateway_coordinator.start_setup_session(
            session_id,
            lifecycle_operation_id,
        )

    async def refresh_gateway_session(
        self,
        session_id: str,
        *,
        owner_private_root: Path | None = None,
        operator_call: MutationCallContext | None = None,
    ) -> IMSetupSessionStatus:
        return await self._gateway_coordinator.refresh_gateway_session(
            session_id,
            owner_private_root=owner_private_root,
            operator_call=operator_call,
        )

    async def reserve_setup_refresh(
        self,
        session_id: str,
        owner: IMProfileOwner,
        *,
        owner_private_root: Path | None = None,
    ) -> IMSetupSessionStatus:
        return await self._gateway_coordinator.reserve_setup_refresh(
            session_id,
            owner,
            owner_private_root=owner_private_root,
        )

    async def start_setup_refresh(
        self,
        session_id: str,
        lifecycle_operation_id: OperationId,
    ) -> IMSetupSessionStatus:
        return await self._gateway_coordinator.start_setup_refresh(
            session_id,
            lifecycle_operation_id,
        )

    def get_gateway_session(self, session_id: str) -> IMSetupSessionStatus:
        return self._gateway_coordinator.get_gateway_session(session_id)

    def get_setup_session_owner(self, session_id: str) -> IMProfileOwner:
        return self._gateway_coordinator.get_setup_session_owner(session_id)

    def cancel_gateway_session(self, session_id: str) -> IMSetupSessionStatus:
        return self._gateway_coordinator.cancel_gateway_session(session_id)

    async def cancel_gateway_session_and_wait(
        self, session_id: str
    ) -> IMSetupSessionStatus:
        return await self._gateway_coordinator.cancel_gateway_session_and_wait(
            session_id
        )

    async def watch_gateway_session(
        self, session_id: str
    ) -> AsyncIterator[IMSetupSessionStatus]:
        async for status in self._gateway_coordinator.watch_gateway_session(session_id):
            yield status

    async def im_profile_snapshot(
        self,
        platform: str,
        name: str,
        *,
        owner: IMProfileOwner,
    ) -> IMProfileSnapshot | None:
        values = await self._plugin_configs.read_owner(platform, owner=owner)
        profile = _profile_by_name(IMPluginConfig.model_validate(values), name)
        return self._profile_snapshot(platform, owner, profile)

    def _profile_snapshot(
        self,
        platform: str,
        owner: IMProfileOwner,
        profile: IMPluginProfileConfig | None,
    ) -> IMProfileSnapshot | None:
        if profile is None:
            return None
        contract = get_im_setup_contract(self._plugin_registry, platform)
        configured = not missing_required_im_fields(
            contract,
            fields=profile.fields,
            secret_refs=profile.secret_refs,
        )
        return IMProfileSnapshot(
            owner=owner,
            platform=platform,
            name=profile.name,
            enabled=profile.enabled,
            configured=configured,
            fields=dict(profile.fields),
            secret_refs={
                key: reference.name for key, reference in profile.secret_refs.items()
            },
        )

    def read_secret_values(self) -> dict[str, str]:
        return self._settings.read_instance_secret_values(self._settings_runtime)

    def resolve_secret_value(self, name: str | None) -> str | None:
        return self._settings.resolve_instance_secret(self._settings_runtime, name)

    def read_model_settings(self) -> ModelSettingsView:
        return self._settings.read_instance_models(self._settings_runtime)

    def read_config(self) -> SetupConfigView:
        return SetupConfigView(models=self.read_model_config())

    async def apply_config(self, patch: SetupConfigPatch) -> SetupConfigView:
        async with self._apply_lock:
            await self._apply_settings_patch(patch)
            return self.read_config()

    async def complete(self, request: SetupCompletionRequest) -> SetupCompletionView:
        async with self._apply_lock:
            if request.models is not None:
                return await self._connect_and_complete(request.models)
            state = self._instance_state()
            if state.setup.phase is SetupPhase.COMPLETE:
                return SetupCompletionView(
                    completed=True,
                    phase=SetupPhase.COMPLETE,
                    message="Setup is already complete.",
                )
            settings = self.read_model_settings()
            secret_values = self.read_secret_values()
            if self._instance_state().log_position != state.log_position:
                raise SetupConfigurationChanged(
                    "Instance settings changed while setup was preparing the default model probe."
                )
            result = await self._provider_smoke_tester.test_saved_default_model(
                settings,
                temperature=state.settings.temperature,
                secret_values=secret_values,
            )
            if not result.ok:
                return SetupCompletionView(
                    completed=False,
                    phase=self._instance_state().setup.phase,
                    message=result.message,
                    model_test=result,
                )
            if self._instance_state().log_position != state.log_position:
                raise SetupConfigurationChanged(
                    "Instance settings changed while setup was verifying the default model."
                )
            return await self._commit_completion(state)

    async def _connect_and_complete(
        self, models: ModelSettingsPatch
    ) -> SetupCompletionView:
        """One test of the connected default, its save, then completion.

        The entry is tested as sent, before anything is written, so a refused
        test leaves the configuration as it was; the saved configuration is
        then exactly the one tested, and completing does not ask again.
        """

        default = next(
            (
                entry
                for entry in models.models
                if str(entry.model_id) == str(models.default_model_id)
            ),
            None,
        )
        if default is None:
            raise ValueError(
                "The connected models do not include their default model "
                f"{str(models.default_model_id)!r}."
            )
        result = await self._provider_smoke_tester.test_provider(
            ProviderTestRequest(model_entry=default)
        )
        if not result.ok:
            return SetupCompletionView(
                completed=False,
                phase=self._instance_state().setup.phase,
                message=result.message,
                model_test=result,
            )
        await self._apply_settings_patch(SetupConfigPatch(models=models))
        saved = self._instance_state()
        if saved.setup.phase is SetupPhase.COMPLETE:
            return SetupCompletionView(
                completed=True,
                phase=SetupPhase.COMPLETE,
                message="Setup is already complete.",
            )
        return await self._commit_completion(saved)

    async def _commit_completion(self, verified: InstanceRows) -> SetupCompletionView:
        """Complete setup at the Instance position whose default was verified."""

        command = self._change_setup_phase_command(
            SetupPhase.COMPLETE,
            expected_instance_position=LogPosition(verified.log_position),
        )
        await self._instance_commands.ask(
            command,
            deadline=create_local_deadline(self._runtime_operation_timeout_seconds),
        )
        return SetupCompletionView(
            completed=True,
            phase=self._instance_state().setup.phase,
            message="The default model passed its inference check.",
        )

    def read_model_config(self) -> ModelSettingsView | None:
        model_settings = self.read_model_settings()
        if (
            not model_settings.default_model_id.strip()
            and len(model_settings.models) == 0
        ):
            return None
        return model_settings

    def im_profiles(self) -> tuple[IMProfileSnapshot, ...]:
        profiles = tuple(
            snapshot
            for spec in self._plugin_registry.list_gateway_specs()
            for profile in self._im_config(
                spec.platform,
                owner=IMProfileOwner.instance(),
            ).profiles
            if (
                snapshot := self._profile_snapshot(
                    spec.platform,
                    IMProfileOwner.instance(),
                    profile,
                )
            )
            is not None
        )
        return tuple(
            sorted(
                profiles,
                key=lambda profile: (
                    not profile.enabled,
                    self._platform_order(profile.platform),
                    profile.name,
                ),
            )
        )

    async def upsert_im_profile(
        self,
        request: IMProfileUpsertRequest,
        *,
        lifecycle_operation_id: OperationId | None = None,
        session_id: str | None = None,
        continuation_deadline_at: float | None = None,
        authenticated_profile: VerifiedMessagingProfile | None = None,
        operator_admission: OperatorIMSetupAdmission | None = None,
    ) -> IMProfileSnapshot:
        """Commit one complete IM connection.

        Completeness is a precondition rather than an afterwards-derived fact:
        an IM connection reaches durable storage only when every required field is
        supplied, so a stored profile is never half-configured. The check runs
        before any credential is written, so a rejected request leaves no
        orphaned secret behind.
        """

        current = IMPluginConfig.model_validate(
            await self._plugin_configs.read_owner(request.platform, owner=request.owner)
        )
        existing = _profile_by_name(current, request.name)
        contract = get_im_setup_contract(self._plugin_registry, request.platform)
        missing = missing_required_im_fields(
            contract,
            fields=request.fields,
            secret_refs={} if existing is None else existing.secret_refs,
        )
        if missing:
            raise ValueError(
                "SetupService.upsert_im_profile: an IM connection is "
                "stored only when every required field is supplied; "
                f"platform={request.platform!r} name={request.name!r} "
                f"missing={list(missing)!r} "
                f"required={list(required_im_field_keys(contract))!r} "
                f"supplied={sorted(key for key, value in request.fields.items() if value)!r}"
            )
        next_profile = IMPluginProfileConfig(
            enabled=request.enabled,
            name=request.name,
            fields=request.fields,
            secret_refs={} if existing is None else existing.secret_refs,
            # A later edit of the same connection keeps who completed its setup.
            setup_principal=request.setup_principal
            or ("" if existing is None else existing.setup_principal),
            account_identity=request.account_identity,
        )
        profiles = tuple(
            profile for profile in current.profiles if profile.name != request.name
        )
        payload = IMPluginConfig(profiles=(*profiles, next_profile)).model_dump(
            mode="json"
        )
        await self._plugin_configs.write(
            request.platform,
            payload,
            _im_config_idempotency_key(
                request.platform,
                payload,
                owner_scope=request.owner.scope,
                owner_id=request.owner.owner_id,
                position=self._instance_state().log_position,
            ),
            owner=request.owner,
            lifecycle_operation_id=lifecycle_operation_id,
            session_id=session_id,
            continuation_deadline_at=continuation_deadline_at,
            authenticated_profile=authenticated_profile,
            operator_admission=operator_admission,
        )
        saved = await self.im_profile_snapshot(
            request.platform,
            request.name,
            owner=request.owner,
        )
        if saved is None:
            raise RuntimeError(
                "SetupService.upsert_im_profile: committed profile is absent; "
                f"platform={request.platform!r} name={request.name!r}"
            )
        return saved

    async def remove_gateway_profile(self, *, platform: str, name: str) -> None:
        """Delete a plugin-owned IM profile and its owned secret refs.

        Removal is idempotent (a missing profile is a no-op) and also retires
        the profile's kernel-committed identity through the existing
        `decide_remove_gateway_profile` authority, which itself refuses a
        profile with a live session.
        """

        current = self._im_config(
            platform,
            owner=IMProfileOwner.instance(),
        )
        existing = _profile_by_name(current, name)
        if existing is None:
            return
        profiles = tuple(
            profile for profile in current.profiles if profile.name != name
        )
        payload = IMPluginConfig(profiles=profiles).model_dump(mode="json")
        await self._plugin_configs.write(
            platform,
            payload,
            _im_config_idempotency_key(
                platform,
                payload,
                owner_scope=OwnerScopeKind.INSTANCE,
                owner_id=IMProfileOwner.instance().owner_id,
                position=self._instance_state().log_position,
            ),
            owner=IMProfileOwner.instance(),
        )
        await GatewaySessionUseCases(
            _GatewayCommandAccess(
                instance_state=self._instance_state,
                instance_commands=self._instance_commands,
                runtime_operation_timeout_seconds=self._runtime_operation_timeout_seconds,
            )
        ).remove_profile(
            gateway_profile_id(IMProfileOwner.instance(), platform, name),
            operation_id=OperationId(f"gateway-profile-remove:{platform}:{name}"),
        )
        if (
            platform == "email"
            and existing.fields.get("sign_in_kind") == MICROSOFT_SIGN_IN_KIND
        ):
            reference = existing.secret_refs.get(MICROSOFT_SIGN_IN_FIELD)
            prefix = plugin_credential_secret_name(
                platform,
                entry_name=name,
                field_name=MICROSOFT_SIGN_IN_FIELD,
                scope=OwnerScopeKind.INSTANCE,
            )
            if reference is not None and (
                reference.name == prefix or reference.name.startswith(f"{prefix}.")
            ):
                await self._settings.remove_instance_secret(
                    self._settings_runtime,
                    reference.name,
                    IdempotencyKey(f"email-sign-out:{reference.name}"),
                )

    async def test_provider(self, request: ProviderTestRequest) -> ProviderTestResponse:
        return await self._provider_smoke_tester.test_provider(request)

    async def test_im(self, request: IMSetupRequest) -> IMTestResponse:
        return await self._gateway_coordinator.test_gateway(request)

    def bind_profile_activator(
        self,
        activator: GatewayProfileActivationPort | None,
    ) -> None:
        self._gateway_coordinator.bind_profile_activator(activator)

    def bind_im_presence(self, source: IMPresenceSource) -> None:
        self._im_presence = source

    def im_presence(self) -> tuple[IMConnectionPresence, ...]:
        source = self._im_presence
        return () if source is None else source.presence()

    async def _apply_settings_patch(self, setup_patch: SetupConfigPatch) -> None:
        model_settings = setup_patch.models
        if model_settings is None:
            return
        patch = ScopedSettingsPatch(
            models=ScopedModelsSettingsPatch(
                default_model_id=model_settings.default_model_id,
                models=model_settings.models,
            ),
        )
        await self._settings.patch_instance(
            self._settings_runtime,
            patch,
            _setup_config_idempotency_key(
                patch, position=self._instance_state().log_position
            ),
        )

    def _im_config(
        self,
        platform: str,
        *,
        owner: IMProfileOwner,
    ) -> IMPluginConfig:
        values = self._plugin_configs.read(
            platform,
            owner=owner,
        )
        if not values:
            return IMPluginConfig()
        return IMPluginConfig.model_validate(values)


def _profile_by_name(
    config: IMPluginConfig,
    name: str,
) -> IMPluginProfileConfig | None:
    return next((profile for profile in config.profiles if profile.name == name), None)


def _im_config_idempotency_key(
    platform: str,
    payload: dict[str, object],
    *,
    owner_scope: OwnerScopeKind,
    owner_id: str,
    position: LogPosition,
) -> IdempotencyKey:
    """One write on the Instance as it stood at `position`.

    The same values written later are a new write, not a repeat of this one: a
    person may remove an account and add it again.
    """

    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(
        f"gateway-profile\0{owner_scope.value}\0{owner_id}\0{platform}\0{position}\0{serialized}".encode()
    ).hexdigest()
    return IdempotencyKey(f"gateway-profile:{digest}")


def _setup_config_idempotency_key(
    patch: ScopedSettingsPatch, *, position: LogPosition
) -> IdempotencyKey:
    serialized = json.dumps(
        patch.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(
        f"setup-config\0{position}\0{serialized}".encode()
    ).hexdigest()
    return IdempotencyKey(f"setup-config:{digest}")
