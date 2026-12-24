from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.plugin.ownership import PluginBinding
from perdura.app.config.service import ConfigService
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.setup.gateway_sessions import GatewaySetupSessionRegistry
from perdura.infra.setup.service import SetupService
from perdura.kernel.instance.plugin_commands import ConfigureInstancePlugin
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.instance.setup import CHANGE_SETUP_PHASE_NAME, ChangeSetupPhase
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import CommandId, LogPosition, MessageId, OccurredAt
from perdura.primitive.setup_phase import SetupPhase

from helpers.instance_rows import instance_receipt, run_command, with_views
from helpers.instance_state import build_empty_instance_state


class FakeInstanceActorRef:
    """Deterministic ActorRef test double backed by the real Commands."""

    def __init__(
        self,
        *,
        phase: SetupPhase,
        plugin_bindings: tuple[PluginBinding, ...] = (),
    ) -> None:
        self._state = with_views(
            build_empty_instance_state(),
            setup=build_empty_instance_state().setup.model_copy(
                update={"phase": phase}
            ),
            plugins=build_empty_instance_state().plugins.model_copy(
                update={"bindings": plugin_bindings}
            ),
        )
        self.commands: list[Command] = []
        self._receipts: dict[CommandId, AppendReceipt] = {}

    def read_state(self) -> InstanceRows:
        return self._state

    @property
    def state(self) -> InstanceRows:
        return self._state

    def command_time(self) -> OccurredAt:
        return OccurredAt(100.0)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        # As the store does, answer a repeated Command from its receipt.
        if command.command_id in self._receipts:
            return self._receipts[command.command_id]
        self._state, facts = run_command(self._state, command.data)
        if isinstance(command.data, ChangeSetupPhase | ConfigureInstancePlugin):
            self.commands.append(command)
        receipt = instance_receipt(self._state, facts)
        self._receipts[command.command_id] = receipt
        return receipt

    async def ask(
        self, input_value: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        del deadline
        return await self.submit_instance(input_value)


class DeterministicSetupCommandFactory:
    """Build stable setup Commands without wall-clock or random input."""

    def __init__(self) -> None:
        self._sequence = 0

    def __call__(
        self,
        phase: SetupPhase,
        *,
        expected_instance_position: LogPosition | None = None,
    ) -> Command:
        self._sequence += 1
        sequence = self._sequence
        return Command(
            command_id=CommandId(f"test-setup-command-{sequence}"),
            name=CHANGE_SETUP_PHASE_NAME,
            data=ChangeSetupPhase(
                phase=phase,
                expected_instance_position=expected_instance_position,
                message_id=MessageId(f"test-setup-message-{sequence}"),
                occurred_at=OccurredAt(float(sequence)),
                caused_by=None,
            ),
        )


@dataclass(frozen=True)
class SetupServiceHarness:
    service: SetupService
    actor: FakeInstanceActorRef
    command_factory: DeterministicSetupCommandFactory


class _EmptyPluginConfigs:
    def read(self, plugin_name: str) -> dict[str, object]:
        del plugin_name
        return {}

    async def write(
        self,
        plugin_name: str,
        values: dict[str, object],
        idempotency_key: IdempotencyKey,
    ) -> None:
        del plugin_name, values, idempotency_key


def build_setup_service(
    *,
    plugin_registry: PluginRegistry,
    config_service: ConfigService,
    session_registry: GatewaySetupSessionRegistry | None = None,
    phase: SetupPhase = SetupPhase.NOT_STARTED,
) -> SetupServiceHarness:
    actor = FakeInstanceActorRef(phase=phase)
    command_factory = DeterministicSetupCommandFactory()
    backend = SecretOperationBackend(
        LocalSecretBackend(config_service.instance_dir / "setup-secrets.json"),
    )
    service = SetupService(
        plugin_registry=plugin_registry,
        config_service=config_service,
        inference_config_reader=lambda: config_service.bootstrap_config,
        session_registry=session_registry or GatewaySetupSessionRegistry(),
        instance_state=actor.read_state,
        instance_commands=actor,
        settings=SettingsUseCases(backend, config_service),
        settings_runtime=actor,
        plugin_configs=_EmptyPluginConfigs(),
        change_setup_phase_command=command_factory,
        runtime_operation_timeout_seconds=30.0,
    )
    return SetupServiceHarness(
        service=service,
        actor=actor,
        command_factory=command_factory,
    )


__all__ = [
    "DeterministicSetupCommandFactory",
    "FakeInstanceActorRef",
    "SetupServiceHarness",
    "build_setup_service",
]
