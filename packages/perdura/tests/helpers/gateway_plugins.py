"""Gateway plugin test helpers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import anyio
from perdura.abi.plugin.gateway import (
    TERMINAL_IM_SETUP_SESSION_STATES,
    IMSetupSessionStatus,
)
from perdura.abi.plugin.im_profile import IMPluginConfig
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind, PluginBinding
from perdura.app.messaging_credential_admission import (
    VerifiedMessagingProfile,
    require_verified_profile_source,
)
from perdura.app.operator_im_setup import OperatorIMSetupAdmission
from perdura.app.plugin.configuration import InstancePluginConfigCommands
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.infra.setup.gateway_sessions import GatewaySetupSessionRegistry
from perdura.infra.setup.service import SetupService
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import MessageId, OperationId
from perdura.primitive.setup_phase import SetupPhase

from helpers.builtin_plugins import register_standard_plugins
from helpers.config_service import (
    TEST_RUNTIME_OPERATION_TIMEOUT_SECONDS,
    build_test_config_service,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.setup_service import (
    DeterministicSetupCommandFactory,
    FakeInstanceActorRef,
)


def register_builtin_gateway_plugins_for_tests(
    registry: PluginRegistry | None = None,
) -> PluginRegistry:
    """Build or populate a gateway-capable test plugin registry."""
    if registry is None:
        registry = PluginRegistry()
        register_standard_plugins(
            PluginContext(
                plugin_name="builtin-test",
                egress=host_configured_egress,
                registry=registry,
                allowed_surfaces=None,
            )
        )
        return registry
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin-test",
            egress=host_configured_egress,
            registry=registry,
            allowed_surfaces=None,
        )
    )
    return registry


class MemorySetupPluginConfigs:
    """In-memory SetupPluginConfigPort for setup-coordination behavior tests."""

    def __init__(self) -> None:
        self._values: dict[tuple[OwnerScopeKind, str, str], dict[str, object]] = {}

    def read(self, plugin_name: str, *, owner: IMProfileOwner) -> dict[str, object]:
        return dict(self._values.get((*owner.contribution_owner, plugin_name), {}))

    async def read_owner(
        self, plugin_name: str, *, owner: IMProfileOwner
    ) -> dict[str, object]:
        return self.read(plugin_name, owner=owner)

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
    ) -> None:
        if operator_admission is not None:
            raise PermissionError(
                "In-memory setup has no authenticated operator writer"
            )
        del (
            idempotency_key,
            lifecycle_operation_id,
            session_id,
            continuation_deadline_at,
        )
        if authenticated_profile is not None:
            require_verified_profile_source(
                authenticated_profile,
                platform=plugin_name,
                owner=owner,
                configuration=IMPluginConfig.model_validate(values),
            )
        self._values[(*owner.contribution_owner, plugin_name)] = dict(values)


class SetupPluginConfigsForTests(Protocol):
    def read(self, plugin_name: str, *, owner: IMProfileOwner) -> dict[str, object]: ...

    async def read_owner(
        self, plugin_name: str, *, owner: IMProfileOwner
    ) -> dict[str, object]:
        return self.read(plugin_name, owner=owner)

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


@dataclass(frozen=True)
class CanonicalInstanceSetupPluginConfigs:
    """Setup port over the production Instance configuration command owner."""

    commands: InstancePluginConfigCommands
    runtime: FakeInstanceActorRef

    def read(self, plugin_name: str, *, owner: IMProfileOwner) -> dict[str, object]:
        if owner != IMProfileOwner.instance():
            raise ValueError(
                "CanonicalInstanceSetupPluginConfigs supports Instance tests only; "
                f"owner={owner.model_dump(mode='json')!r}"
            )
        return self.commands.read(self.runtime, plugin_name)

    async def read_owner(
        self, plugin_name: str, *, owner: IMProfileOwner
    ) -> dict[str, object]:
        return self.read(plugin_name, owner=owner)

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
    ) -> None:
        if (
            operator_admission is not None
            or lifecycle_operation_id is not None
            or session_id is not None
            or continuation_deadline_at is not None
        ):
            raise PermissionError(
                "CanonicalInstanceSetupPluginConfigs cannot commit a Context lifecycle"
            )
        if owner != IMProfileOwner.instance():
            raise ValueError(
                "CanonicalInstanceSetupPluginConfigs supports Instance tests only; "
                f"owner={owner.model_dump(mode='json')!r}"
            )
        binding = self.runtime.state.plugins.binding(plugin_name)
        if binding is None:
            raise ValueError(
                "CanonicalInstanceSetupPluginConfigs requires a binding; "
                f"plugin_name={plugin_name!r}"
            )
        await self.commands.write(
            self.runtime,
            plugin_name,
            str(binding.version),
            values,
            idempotency_key,
            authenticated_profile=authenticated_profile,
        )


@dataclass(frozen=True)
class GatewayOnboardingHarness:
    service: SetupService
    actor: FakeInstanceActorRef
    registry: PluginRegistry
    plugin_configs: SetupPluginConfigsForTests
    backend: SecretOperationBackend
    session_registry: GatewaySetupSessionRegistry


def build_gateway_onboarding_harness(
    tmp_path: Path,
    *,
    registry: PluginRegistry | None = None,
    phase: SetupPhase = SetupPhase.COMPLETE,
) -> GatewayOnboardingHarness:
    """Wire a real SetupService over an in-memory config store and a real
    secret backend, so onboarding persistence and secret resolution are exercised
    end-to-end without production message-log wiring."""
    gateway_registry = (
        registry
        if registry is not None
        else register_builtin_gateway_plugins_for_tests()
    )
    config_service = build_test_config_service(tmp_path)
    packages = {
        str(package.manifest.name): package
        for package in gateway_registry.list_plugin_packages()
    }
    configured_platforms = tuple(
        spec.platform
        for spec in gateway_registry.list_gateway_specs()
        if spec.platform != "dashboard"
    )
    canonical_config_available = all(
        platform in packages for platform in configured_platforms
    )
    bindings = tuple(
        PluginBinding(
            name=package.manifest.name,
            version=package.manifest.version,
            content_digest=package.content_digest,
            binding_message_id=MessageId(f"{name}-test-binding"),
        )
        for name, package in packages.items()
        if name in configured_platforms
    )
    actor = FakeInstanceActorRef(phase=phase, plugin_bindings=bindings)
    session_registry = GatewaySetupSessionRegistry()
    backend = SecretOperationBackend(
        config_service.instance_dir / "setup-secret-operations.json",
        LocalSecretBackend(config_service.instance_dir / "setup-secrets.json"),
    )
    settings = SettingsUseCases(backend, config_service)
    plugin_configs: SetupPluginConfigsForTests = (
        CanonicalInstanceSetupPluginConfigs(
            commands=InstancePluginConfigCommands(gateway_registry, settings),
            runtime=actor,
        )
        if canonical_config_available
        else MemorySetupPluginConfigs()
    )
    service = SetupService(
        plugin_registry=gateway_registry,
        config_service=config_service,
        inference_config_reader=lambda: config_service.bootstrap_config,
        session_registry=session_registry,
        instance_state=actor.read_state,
        instance_commands=actor,
        settings=settings,
        settings_runtime=actor,
        plugin_configs=plugin_configs,
        change_setup_phase_command=DeterministicSetupCommandFactory(),
        runtime_operation_timeout_seconds=TEST_RUNTIME_OPERATION_TIMEOUT_SECONDS,
    )
    return GatewayOnboardingHarness(
        service=service,
        actor=actor,
        registry=gateway_registry,
        plugin_configs=plugin_configs,
        backend=backend,
        session_registry=session_registry,
    )


async def await_gateway_terminal_state(
    service: SetupService, session_id: str
) -> IMSetupSessionStatus:
    """Observe completion through the session stream, including in-flight starts."""
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async for status in service.watch_gateway_session(session_id):
            if status.state in TERMINAL_IM_SETUP_SESSION_STATES:
                return status
    raise AssertionError(f"setup session stream ended before settlement: {session_id}")
