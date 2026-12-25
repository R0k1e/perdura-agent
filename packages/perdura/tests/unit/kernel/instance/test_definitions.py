from __future__ import annotations

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.instance_state import (
    build_empty_instance_settings,
    build_empty_instance_state,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.instance.context_provisioning import (
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.context_provisioning_definitions import (
    ACKNOWLEDGE_CONTEXT,
    CONTEXT_PROVISIONING,
    CONTEXT_READY,
    PROVISION_CONTEXT,
    AcknowledgeContext,
    ProvisionContext,
)
from perdura.kernel.instance.definition_state import (
    refuse_instance_object_fact_reducer,
)
from perdura.kernel.instance.definitions import (
    build_instance_command_definitions,
    build_instance_message_definitions,
    instance_message_definitions,
)
from perdura.kernel.instance.gateways import (
    EMAIL_BINDING_REMOVED,
    EMAIL_BINDING_SET,
    EMAIL_CONNECTION_REGISTERED,
    EMAIL_CONNECTION_REMOVED,
    GATEWAY_PROFILE_REGISTERED,
    GATEWAY_PROFILE_REMOVED,
    REGISTER_EMAIL_CONNECTION,
    REGISTER_GATEWAY_PROFILE,
    REMOVE_EMAIL_BINDING,
    REMOVE_EMAIL_CONNECTION,
    REMOVE_GATEWAY_PROFILE,
    SET_EMAIL_BINDING,
)
from perdura.kernel.instance.settings_models import (
    CHANGE_ALWAYS_ALLOW_NAME,
    CHANGE_INSTANCE_SETTINGS_NAME,
    INSTANCE_SECRET_BINDING_REMOVED_NAME,
    INSTANCE_SECRET_BINDING_SET_NAME,
    INSTANCE_SETTINGS_CHANGED_NAME,
    REMOVE_INSTANCE_SECRET_BINDING_NAME,
    SET_INSTANCE_SECRET_BINDING_NAME,
    ChangeInstanceSettings,
    InstanceSettingsPatch,
    RemoveInstanceSecretBinding,
    SetInstanceSecretBinding,
)
from perdura.kernel.instance.setup import (
    CHANGE_SETUP_PHASE_NAME,
    SETUP_PHASE_CHANGED_NAME,
    ChangeSetupPhase,
)
from perdura.kernel.instance.transitions import (
    INSTANCE_TRANSITIONS,
    apply_instance_fact,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.kernel.resource.models import ResourceRecord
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
from pydantic import BaseModel


def _effective_message_definitions():
    effective, _installer = compose_effective_message_definition_registry(
        build_instance_message_definitions()
    )
    return effective


def _resource_invalid(record: ResourceRecord, state: BaseModel) -> bool:
    del record, state
    return False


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


def test_instance_catalog_closes_over_retained_native_operations() -> None:
    commands = build_instance_command_definitions(
        message_definitions=_effective_message_definitions(),
        resource_integrity_validator=_resource_invalid,
    )
    messages = build_instance_message_definitions()
    assert commands.is_closed
    assert messages.is_closed
    for name in (
        REGISTER_GATEWAY_PROFILE,
        REMOVE_GATEWAY_PROFILE,
        REGISTER_EMAIL_CONNECTION,
        REMOVE_EMAIL_CONNECTION,
        SET_EMAIL_BINDING,
        REMOVE_EMAIL_BINDING,
    ):
        commands.resolve(name)
    for name in (
        GATEWAY_PROFILE_REGISTERED,
        GATEWAY_PROFILE_REMOVED,
        EMAIL_CONNECTION_REGISTERED,
        EMAIL_CONNECTION_REMOVED,
        EMAIL_BINDING_SET,
        EMAIL_BINDING_REMOVED,
    ):
        assert messages.resolve(name, SchemaVersion(1)).scope is MessageScope.INSTANCE
    for command_name, fact_name in (
        (CHANGE_SETUP_PHASE_NAME, SETUP_PHASE_CHANGED_NAME),
        (PROVISION_CONTEXT, CONTEXT_PROVISIONING),
        (ACKNOWLEDGE_CONTEXT, CONTEXT_READY),
        (CHANGE_INSTANCE_SETTINGS_NAME, INSTANCE_SETTINGS_CHANGED_NAME),
        (CHANGE_ALWAYS_ALLOW_NAME, INSTANCE_SETTINGS_CHANGED_NAME),
        (SET_INSTANCE_SECRET_BINDING_NAME, INSTANCE_SECRET_BINDING_SET_NAME),
        (REMOVE_INSTANCE_SECRET_BINDING_NAME, INSTANCE_SECRET_BINDING_REMOVED_NAME),
    ):
        assert commands.resolve(command_name).emitted_message_names == (fact_name,)
        assert (
            messages.resolve(fact_name, SchemaVersion(1)).scope is MessageScope.INSTANCE
        )


def test_setup_provisioning_and_readiness_update_only_their_owned_slice() -> None:
    commands = build_instance_command_definitions(
        message_definitions=_effective_message_definitions(),
        resource_integrity_validator=_resource_invalid,
    )
    initial = InstanceState(
        log_position=LogPosition(41), settings=build_empty_instance_settings()
    )
    setup_fact = commands.decide(_setup_command(SetupPhase.INCOMPLETE), initial)[0]
    after_setup = apply_instance_fact(initial, setup_fact)
    assert isinstance(after_setup, InstanceState)
    assert after_setup.log_position == initial.log_position
    assert after_setup.setup.phase is SetupPhase.INCOMPLETE
    assert after_setup.contexts == initial.contexts
    assert after_setup.settings == initial.settings
    provision_fact = commands.decide(_provision_command("personal"), after_setup)[0]
    provisioned = apply_instance_fact(after_setup, provision_fact)
    assert isinstance(provisioned, InstanceState)
    assert provisioned.log_position == initial.log_position
    assert provisioned.setup == after_setup.setup
    assert provisioned.settings == after_setup.settings
    assert provisioned.contexts.personal_context_id == ContextId("personal")
    assert provisioned.contexts.entries[0].phase is ContextProvisioningPhase.INTENT
    acknowledgement = Command(
        command_id=CommandId("ack-personal"),
        name=ACKNOWLEDGE_CONTEXT,
        data=AcknowledgeContext(
            context_id=ContextId("personal"),
            provisioning_message_id=provision_fact.meta.id,
            opened_message_id=MessageId("opened-personal"),
            message_id=MessageId("ack-personal"),
            occurred_at=OccurredAt(25),
        ),
    )
    ready_fact = commands.decide(acknowledgement, provisioned)[0]
    ready = apply_instance_fact(provisioned, ready_fact)
    assert isinstance(ready, InstanceState)
    assert ready.log_position == initial.log_position
    assert ready.setup == provisioned.setup
    assert ready.settings == provisioned.settings
    assert ready.contexts.entries[0].phase is ContextProvisioningPhase.READY
    assert ready.contexts.entries[0].opened_message_id == MessageId("opened-personal")


def test_settings_and_secret_commands_update_only_the_settings_slice() -> None:
    commands = build_instance_command_definitions(
        message_definitions=_effective_message_definitions(),
        resource_integrity_validator=_resource_invalid,
    )
    initial = InstanceState(
        log_position=LogPosition(41),
        settings=build_empty_instance_settings(),
    )

    settings_fact = commands.decide(_settings_command(7), initial)[0]
    changed = apply_instance_fact(
        initial,
        settings_fact,
    )
    assert isinstance(changed, InstanceState)
    assert changed.settings.seed == 7
    assert changed.setup == initial.setup
    assert changed.contexts == initial.contexts

    set_fact = commands.decide(_set_secret_command("MODEL_KEY", "revision-1"), changed)[
        0
    ]
    bound = apply_instance_fact(changed, set_fact)
    assert isinstance(bound, InstanceState)
    assert tuple(item.name for item in bound.settings.secret_bindings) == ("MODEL_KEY",)

    remove_fact = commands.decide(_remove_secret_command("MODEL_KEY"), bound)[0]
    removed = apply_instance_fact(bound, remove_fact)
    assert isinstance(removed, InstanceState)
    assert removed.settings.secret_bindings == ()


def test_context_admission_reads_the_current_directory_and_requires_receipt_replay() -> (
    None
):
    commands = build_instance_command_definitions(
        message_definitions=_effective_message_definitions(),
        resource_integrity_validator=_resource_invalid,
    )
    command = _provision_command("personal")
    initial = build_empty_instance_state()
    assert commands.authorize(command, initial)
    fact = commands.decide(command, initial)[0]
    indexed = apply_instance_fact(initial, fact)
    assert isinstance(indexed, InstanceState)
    assert commands.authorize(command, indexed)
    with pytest.raises(ValueError, match="already has a committed intent"):
        commands.decide(command, indexed)


def test_instance_mutation_fingerprints_ignore_message_envelope_identity() -> None:
    commands = build_instance_command_definitions(
        message_definitions=_effective_message_definitions(),
        resource_integrity_validator=_resource_invalid,
    )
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

    assert commands.fingerprint(provisioning) == commands.fingerprint(
        provisioning_retry
    )
    assert commands.fingerprint(settings) == commands.fingerprint(settings_retry)
    assert commands.fingerprint(secret) == commands.fingerprint(secret_retry)


def test_a_core_fact_that_changes_an_object_refuses_its_definition_reducer() -> None:
    """Folding an object fact through its definition must not look like success."""

    state = build_empty_instance_state()
    commands = build_instance_command_definitions(
        message_definitions=_effective_message_definitions(),
        resource_integrity_validator=_resource_invalid,
    )
    (fact,) = commands.decide(_settings_command(7), state)
    definition = build_instance_message_definitions().resolve_current(fact.meta.name)

    with pytest.raises(RuntimeError, match="apply_instance_fact"):
        definition.reducer(state, fact)
    assert apply_instance_fact(state, fact).settings.seed == 7
    for item in instance_message_definitions():
        refuses = item.reducer is refuse_instance_object_fact_reducer
        assert refuses == (item.name in INSTANCE_TRANSITIONS), item.name
