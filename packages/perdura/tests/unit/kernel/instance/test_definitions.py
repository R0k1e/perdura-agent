from __future__ import annotations

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.instance_rows import InstanceDesk, after_commands, instance_rows
from helpers.instance_state import (
    build_empty_instance_settings,
    build_empty_instance_state,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.instance.context_provisioning import (
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.context_provisioning_commands import (
    PROVISION_CONTEXT,
    AcknowledgeContext,
    ProvisionContext,
)
from perdura.kernel.instance.definitions import (
    INSTANCE_COMMANDS,
    INSTANCE_FACTS,
    build_instance_message_definitions,
)
from perdura.kernel.instance.settings_models import (
    CHANGE_INSTANCE_SETTINGS_NAME,
    REMOVE_INSTANCE_SECRET_BINDING_NAME,
    SET_INSTANCE_SECRET_BINDING_NAME,
    ChangeInstanceSettings,
    InstanceSettingsPatch,
    RemoveInstanceSecretBinding,
    SetInstanceSecretBinding,
)
from perdura.kernel.instance.setup import (
    CHANGE_SETUP_PHASE_NAME,
    ChangeSetupPhase,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    SchemaVersion,
    SecretName,
    SecretRevision,
)
from perdura.primitive.setup_phase import SetupPhase


def _fingerprint(command: Command) -> str:
    return INSTANCE_COMMANDS[command.name].fingerprint(command)


def _setup_command(phase: SetupPhase) -> Command:
    return Command(
        command_id=CommandId(f"setup-{phase.value}"),
        name=CHANGE_SETUP_PHASE_NAME,
        data=ChangeSetupPhase(
            phase=phase,
            message_id=MessageId(f"setup-message-{phase.value}"),
            occurred_at=OccurredAt(10.0),
            caused_by=None,
        ),
    )


def _provision_command(context_id: str) -> Command:
    owner = ContextId(context_id)
    return Command(
        command_id=CommandId(f"provision-{context_id}"),
        name=PROVISION_CONTEXT,
        data=ProvisionContext(
            intent=ContextProvisioningIntent(
                context_id=owner,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                operation_id=OperationId(f"provision-{context_id}"),
                title="Personal",
                instructions="Coordinate work",
                initial_responsible=responsible_descriptor(owner),
                initial_declarations=ContextDeclarations(),
                parent_endpoint=None,
            ),
            message_id=MessageId(f"provision-message-{context_id}"),
            occurred_at=OccurredAt(20.0),
        ),
    )


def _settings_command(seed: int) -> Command:
    return Command(
        command_id=CommandId(f"settings-{seed}"),
        name=CHANGE_INSTANCE_SETTINGS_NAME,
        data=ChangeInstanceSettings(
            patch=InstanceSettingsPatch(seed=seed),
            message_id=MessageId(f"settings-message-{seed}"),
            occurred_at=OccurredAt(30.0),
            caused_by=None,
        ),
    )


def _set_secret_command(name: str, revision: str) -> Command:
    return Command(
        command_id=CommandId(f"set-secret-{name}-{revision}"),
        name=SET_INSTANCE_SECRET_BINDING_NAME,
        data=SetInstanceSecretBinding(
            binding_identity=derive_secret_binding_id(
                CommandId("snapshot-fixture:test_definitions.py"), SecretName(name)
            ),
            name=SecretName(name),
            secret_revision=SecretRevision(revision),
            message_id=MessageId(f"set-secret-message-{name}-{revision}"),
            occurred_at=OccurredAt(31.0),
            caused_by=None,
        ),
    )


def _remove_secret_command(name: str) -> Command:
    return Command(
        command_id=CommandId(f"remove-secret-{name}"),
        name=REMOVE_INSTANCE_SECRET_BINDING_NAME,
        data=RemoveInstanceSecretBinding(
            name=SecretName(name),
            message_id=MessageId(f"remove-secret-message-{name}"),
            occurred_at=OccurredAt(32.0),
            caused_by=None,
        ),
    )


def test_empty_instance_starts_without_provisioned_contexts_or_open_resources() -> None:
    state = build_empty_instance_state()
    assert state.log_position == LogPosition(0)
    assert state.setup.phase is SetupPhase.NOT_STARTED
    assert state.settings.seed == 42
    assert state.contexts.entries == ()
    assert state.contexts.personal_context_id is None
    assert state.plugins.packages == ()
    assert state.plugins.bindings == ()
    assert state.gateways.sessions == ()
    assert state.webhooks.endpoints == ()
    assert state.resources.records == ()


def test_the_catalog_defines_every_instance_fact() -> None:
    messages = build_instance_message_definitions()
    assert messages.is_closed
    for name in INSTANCE_FACTS:
        assert messages.resolve(name, SchemaVersion(1)).scope is MessageScope.INSTANCE


def test_setup_provisioning_and_readiness_change_only_their_own_objects() -> None:
    desk = InstanceDesk(
        instance_rows(
            log_position=LogPosition(41), settings=build_empty_instance_settings()
        )
    )
    initial = desk.rows
    desk.run(_setup_command(SetupPhase.INCOMPLETE).data)
    after_setup = desk.rows
    assert after_setup.log_position == LogPosition(42)
    assert after_setup.setup.phase is SetupPhase.INCOMPLETE
    assert after_setup.contexts == initial.contexts
    assert after_setup.settings == initial.settings
    (provision_fact,) = desk.run(_provision_command("personal").data)
    provisioned = desk.rows
    assert provisioned.setup == after_setup.setup
    assert provisioned.settings == after_setup.settings
    assert provisioned.contexts.personal_context_id == ContextId("personal")
    assert provisioned.contexts.entries[0].phase is ContextProvisioningPhase.INTENT
    desk.run(
        AcknowledgeContext(
            context_id=ContextId("personal"),
            provisioning_message_id=provision_fact.meta.id,
            opened_message_id=MessageId("opened-personal"),
            message_id=MessageId("ack-personal"),
            occurred_at=OccurredAt(25),
        )
    )
    ready = desk.rows
    assert ready.setup == provisioned.setup
    assert ready.settings == provisioned.settings
    assert ready.contexts.entries[0].phase is ContextProvisioningPhase.READY
    assert ready.contexts.entries[0].opened_message_id == MessageId("opened-personal")


def test_settings_and_secret_commands_change_only_the_settings() -> None:
    initial = build_empty_instance_state()

    changed = after_commands(initial, _settings_command(7).data)
    assert changed.settings.seed == 7
    assert changed.setup == initial.setup
    assert changed.contexts == initial.contexts

    bound = after_commands(changed, _set_secret_command("MODEL_KEY", "revision-1").data)
    assert tuple(item.name for item in bound.settings.secret_bindings) == ("MODEL_KEY",)

    removed = after_commands(bound, _remove_secret_command("MODEL_KEY").data)
    assert removed.settings.secret_bindings == ()


def test_a_context_is_provisioned_once() -> None:
    command = _provision_command("personal")
    indexed = after_commands(build_empty_instance_state(), command.data)
    with pytest.raises(ValueError, match="already has a committed intent"):
        after_commands(indexed, command.data)


def test_instance_mutation_fingerprints_ignore_message_envelope_identity() -> None:
    provisioning = _provision_command("job-fingerprint")
    provisioning_retry = provisioning.model_copy(
        update={
            "data": provisioning.data.model_copy(
                update={
                    "message_id": MessageId("different-provision-message"),
                    "occurred_at": OccurredAt(97.0),
                }
            )
        }
    )
    settings = _settings_command(7)
    settings_retry = settings.model_copy(
        update={
            "data": settings.data.model_copy(
                update={
                    "message_id": MessageId("different-settings-message"),
                    "occurred_at": OccurredAt(99.0),
                }
            )
        }
    )
    secret = _set_secret_command("MODEL_KEY", "revision-1")
    secret_retry = secret.model_copy(
        update={
            "data": secret.data.model_copy(
                update={
                    "message_id": MessageId("different-secret-message"),
                    "occurred_at": OccurredAt(100.0),
                }
            )
        }
    )

    assert _fingerprint(provisioning) == _fingerprint(provisioning_retry)
    assert _fingerprint(settings) == _fingerprint(settings_retry)
    assert _fingerprint(secret) == _fingerprint(secret_retry)
