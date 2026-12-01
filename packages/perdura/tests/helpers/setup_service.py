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
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.plugin_commands import (
    ConfigureInstancePlugin,
    decide_configure_instance_plugin,
)
from perdura.kernel.instance.plugin_messages import reduce_instance_plugin_message
from perdura.kernel.instance.settings import (
    decide_instance_secret_binding_removal,
    reduce_instance_secret_binding_removed,
    reduce_instance_secret_binding_set,
    reduce_instance_settings_changed,
)
from perdura.kernel.instance.settings_models import (
    ChangeInstanceSettings,
    InstanceSecretBindingSet,
    InstanceSettingsChanged,
    RemoveInstanceSecretBinding,
    SetInstanceSecretBinding,
)
from perdura.kernel.instance.setup import (
    CHANGE_SETUP_PHASE_NAME,
    ChangeSetupPhase,
    SetupConfigurationChanged,
    build_setup_phase_changed_message,
    decide_setup_phase_change,
    reduce_setup_phase_changed,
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
    SchemaVersion,
)
from perdura.primitive.setup_phase import SetupPhase

from helpers.instance_state import build_empty_instance_state
from packages.perdura.tests.helpers.actor_deadline import actor_test_deadline


class FakeInstanceActorRef:
    """Deterministic ActorRef test double backed by the real setup reducer."""

    def __init__(
        self,
        *,
        phase: SetupPhase,
        plugin_bindings: tuple[PluginBinding, ...] = (),
    ) -> None:
        self._state = build_empty_instance_state().model_copy(
            update={
                "setup": build_empty_instance_state().setup.model_copy(
                    update={"phase": phase}
                ),
                "plugins": build_empty_instance_state().plugins.model_copy(
                    update={"bindings": plugin_bindings}
                ),
            }
        )
        self.commands: list[Command] = []

    def read_state(self) -> InstanceState:
        return self._state

    @property
    def state(self) -> InstanceState:
        return self._state

    def command_time(self) -> OccurredAt:
        return OccurredAt(100.0)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        data = command.data
        if isinstance(data, ChangeInstanceSettings):
            settings = reduce_instance_settings_changed(
                self._state.settings,
                InstanceSettingsChanged(patch=data.patch),
                message_id=data.message_id,
            )
        elif isinstance(data, SetInstanceSecretBinding):
            settings = reduce_instance_secret_binding_set(
                self._state.settings,
                InstanceSecretBindingSet(
                    binding_identity=data.binding_identity,
                    name=data.name,
                    revision=data.secret_revision,
                ),
            )
        elif isinstance(data, RemoveInstanceSecretBinding):
            settings = reduce_instance_secret_binding_removed(
                self._state.settings,
                decide_instance_secret_binding_removal(data, self._state.settings),
            )
        elif isinstance(data, ConfigureInstancePlugin):
            plugins = self._state.plugins
            for message in decide_configure_instance_plugin(data, plugins):
                plugins = reduce_instance_plugin_message(plugins, message)
            position = LogPosition(self._state.log_position + 1)
            self._state = self._state.model_copy(
                update={"plugins": plugins, "log_position": position}
            )
            self.commands.append(command)
            return AppendReceipt(
                first_position=position,
                last_position=position,
                message_ids=(data.message_id,),
            )
        else:
            return await self.ask(command, deadline=actor_test_deadline())
        self._state = self._state.model_copy(update={"settings": settings})
        position = LogPosition(self._state.log_position + 1)
        return AppendReceipt(
            first_position=position,
            last_position=position,
            message_ids=(data.message_id,),
        )

    async def ask(
        self,
        input_value: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        del deadline
        if input_value.name != CHANGE_SETUP_PHASE_NAME:
            raise ValueError(
                "FakeInstanceActorRef.ask: expected setup phase Command; "
                f"name={input_value.name!r}"
            )
        if input_value.schema_version != SchemaVersion(1):
            raise ValueError(
                "FakeInstanceActorRef.ask: expected schema version 1; "
                f"version={input_value.schema_version}"
            )
        change = input_value.data
        if not isinstance(change, ChangeSetupPhase):
            raise TypeError(
                "FakeInstanceActorRef.ask: expected ChangeSetupPhase; "
                f"data_type={type(change).__qualname__}"
            )
        if (
            change.expected_instance_position is not None
            and change.expected_instance_position != self._state.log_position
        ):
            raise SetupConfigurationChanged("stale setup configuration")
        payload = decide_setup_phase_change(change, self._state.setup)
        message = build_setup_phase_changed_message(change, payload)
        position = LogPosition(self._state.log_position + 1)
        next_setup = reduce_setup_phase_changed(self._state.setup, payload)
        self._state = self._state.model_copy(
            update={"log_position": position, "setup": next_setup}
        )
        self.commands.append(input_value)
        return AppendReceipt(
            first_position=position,
            last_position=position,
            message_ids=(message.meta.id,),
        )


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
        config_service.instance_dir / "setup-secret-operations.json",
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
