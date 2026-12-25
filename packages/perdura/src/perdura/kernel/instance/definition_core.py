"""Setup, Context provisioning, and instance-settings registry definitions."""

from __future__ import annotations

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.kernel.instance.context_provisioning_definitions import (
    context_provisioning_command_definitions,
    context_provisioning_message_definitions,
)
from perdura.kernel.instance.definition_state import (
    instance_state,
    reduce_instance_observation_only,
    refuse_instance_object_fact_reducer,
)
from perdura.kernel.instance.run_manifest import (
    run_manifest_command_definitions,
    run_manifest_message_definitions,
)
from perdura.kernel.instance.settings import (
    build_instance_secret_binding_removed_message,
    build_instance_secret_binding_set_message,
    build_instance_settings_changed_message,
    decide_always_allow_change,
    decide_instance_secret_binding_removal,
    decide_instance_secret_binding_set,
    decide_instance_settings_change,
)
from perdura.kernel.instance.settings_models import (
    CHANGE_ALWAYS_ALLOW_NAME,
    CHANGE_INSTANCE_SETTINGS_NAME,
    INSTANCE_SECRET_BINDING_REMOVED_NAME,
    INSTANCE_SECRET_BINDING_SET_NAME,
    INSTANCE_SETTINGS_CHANGED_NAME,
    REMOVE_INSTANCE_SECRET_BINDING_NAME,
    SET_INSTANCE_SECRET_BINDING_NAME,
    AlwaysAllowFingerprint,
    ChangeAlwaysAllow,
    ChangeInstanceSettings,
    InstanceSecretBindingRemoved,
    InstanceSecretBindingRemoveFingerprint,
    InstanceSecretBindingSet,
    InstanceSecretBindingSetFingerprint,
    InstanceSettingsChanged,
    InstanceSettingsFingerprint,
    RemoveInstanceSecretBinding,
    SetInstanceSecretBinding,
    project_always_allow_fingerprint,
    project_instance_secret_remove_fingerprint,
    project_instance_secret_set_fingerprint,
    project_instance_settings_fingerprint,
)
from perdura.kernel.instance.setup import (
    CHANGE_SETUP_PHASE_NAME,
    SETUP_PHASE_CHANGED_NAME,
    ChangeSetupPhase,
    SetupConfigurationChanged,
    SetupPhaseChanged,
    build_setup_phase_changed_message,
    decide_setup_phase_change,
)
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    FingerprintProjector,
    default_fingerprint_projector,
)
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel


def _validate[ModelT: BaseModel](
    data: BaseModel,
    model_type: type[ModelT],
    location: str,
) -> ModelT:
    return require_closed_frozen_model_instance(
        data,
        model_type=model_type,
        location=location,
    )


def _change_settings(data: BaseModel) -> ChangeInstanceSettings:
    return require_closed_frozen_model_instance(
        data,
        model_type=ChangeInstanceSettings,
        location="instance definitions ChangeInstanceSettings",
    )


def _change_always_allow(data: BaseModel) -> ChangeAlwaysAllow:
    return require_closed_frozen_model_instance(
        data,
        model_type=ChangeAlwaysAllow,
        location="instance definitions ChangeAlwaysAllow",
    )


def _set_secret_binding(data: BaseModel) -> SetInstanceSecretBinding:
    return require_closed_frozen_model_instance(
        data,
        model_type=SetInstanceSecretBinding,
        location="instance definitions SetInstanceSecretBinding",
    )


def _remove_secret_binding(data: BaseModel) -> RemoveInstanceSecretBinding:
    return require_closed_frozen_model_instance(
        data,
        model_type=RemoveInstanceSecretBinding,
        location="instance definitions RemoveInstanceSecretBinding",
    )


def _authorize_setup(data: BaseModel, state: BaseModel) -> bool:
    _validate(data, ChangeSetupPhase, "instance definitions ChangeSetupPhase")
    instance_state(state, location="setup authorizer state")
    return True


def _authorize_settings(data: BaseModel, state: BaseModel) -> bool:
    _change_settings(data)
    instance_state(state, location="settings authorizer state")
    return True


def _authorize_always_allow(data: BaseModel, state: BaseModel) -> bool:
    _change_always_allow(data)
    instance_state(state, location="always allow authorizer state")
    return True


def _authorize_secret_set(data: BaseModel, state: BaseModel) -> bool:
    _set_secret_binding(data)
    instance_state(state, location="secret set authorizer state")
    return True


def _authorize_secret_remove(data: BaseModel, state: BaseModel) -> bool:
    command = _remove_secret_binding(data)
    settings = instance_state(
        state, location="secret removal authorizer state"
    ).settings
    return any(binding.name == command.name for binding in settings.secret_bindings)


def _decide_setup(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _validate(data, ChangeSetupPhase, "instance definitions ChangeSetupPhase")
    current_state = instance_state(state, location="setup decision state")
    if (
        command.expected_instance_position is not None
        and command.expected_instance_position != current_state.log_position
    ):
        raise SetupConfigurationChanged(
            "setup completion expected instance position "
            f"{command.expected_instance_position}, found {current_state.log_position}"
        )
    setup = current_state.setup
    return (
        build_setup_phase_changed_message(
            command, decide_setup_phase_change(command, setup)
        ),
    )


def _decide_settings(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _change_settings(data)
    settings = instance_state(state, location="settings decision state").settings
    return (
        build_instance_settings_changed_message(
            command,
            decide_instance_settings_change(command, settings),
        ),
    )


def _decide_always_allow(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _change_always_allow(data)
    settings = instance_state(state, location="always allow decision state").settings
    return (
        build_instance_settings_changed_message(
            command,
            decide_always_allow_change(command, settings),
        ),
    )


def _decide_secret_set(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _set_secret_binding(data)
    settings = instance_state(state, location="secret set decision state").settings
    return (
        build_instance_secret_binding_set_message(
            command,
            decide_instance_secret_binding_set(command, settings),
        ),
    )


def _decide_secret_remove(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _remove_secret_binding(data)
    settings = instance_state(state, location="secret removal decision state").settings
    return (
        build_instance_secret_binding_removed_message(
            command,
            decide_instance_secret_binding_removal(command, settings),
        ),
    )


def core_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        *context_provisioning_command_definitions(),
        CommandDefinition(
            name=CHANGE_SETUP_PHASE_NAME,
            actor_scope=ActorScope.INSTANCE,
            input_model=ChangeSetupPhase,
            fingerprint_projector=default_fingerprint_projector(ChangeSetupPhase),
            authorizer=_authorize_setup,
            decision=_decide_setup,
            emitted_message_names=(SETUP_PHASE_CHANGED_NAME,),
        ),
        *_settings_command_definitions(),
    )


def _settings_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=CHANGE_INSTANCE_SETTINGS_NAME,
            actor_scope=ActorScope.INSTANCE,
            input_model=ChangeInstanceSettings,
            fingerprint_projector=FingerprintProjector(
                projection_model=InstanceSettingsFingerprint,
                covered_input_fields=tuple(ChangeInstanceSettings.model_fields),
                project=lambda data: project_instance_settings_fingerprint(
                    _change_settings(data)
                ),
            ),
            authorizer=_authorize_settings,
            decision=_decide_settings,
            emitted_message_names=(INSTANCE_SETTINGS_CHANGED_NAME,),
        ),
        CommandDefinition(
            name=CHANGE_ALWAYS_ALLOW_NAME,
            actor_scope=ActorScope.INSTANCE,
            input_model=ChangeAlwaysAllow,
            fingerprint_projector=FingerprintProjector(
                projection_model=AlwaysAllowFingerprint,
                covered_input_fields=tuple(ChangeAlwaysAllow.model_fields),
                project=lambda data: project_always_allow_fingerprint(
                    _change_always_allow(data)
                ),
            ),
            authorizer=_authorize_always_allow,
            decision=_decide_always_allow,
            emitted_message_names=(INSTANCE_SETTINGS_CHANGED_NAME,),
        ),
        CommandDefinition(
            name=SET_INSTANCE_SECRET_BINDING_NAME,
            actor_scope=ActorScope.INSTANCE,
            input_model=SetInstanceSecretBinding,
            fingerprint_projector=FingerprintProjector(
                projection_model=InstanceSecretBindingSetFingerprint,
                covered_input_fields=tuple(SetInstanceSecretBinding.model_fields),
                project=lambda data: project_instance_secret_set_fingerprint(
                    _set_secret_binding(data)
                ),
            ),
            authorizer=_authorize_secret_set,
            decision=_decide_secret_set,
            emitted_message_names=(INSTANCE_SECRET_BINDING_SET_NAME,),
        ),
        CommandDefinition(
            name=REMOVE_INSTANCE_SECRET_BINDING_NAME,
            actor_scope=ActorScope.INSTANCE,
            input_model=RemoveInstanceSecretBinding,
            fingerprint_projector=FingerprintProjector(
                projection_model=InstanceSecretBindingRemoveFingerprint,
                covered_input_fields=tuple(RemoveInstanceSecretBinding.model_fields),
                project=lambda data: project_instance_secret_remove_fingerprint(
                    _remove_secret_binding(data)
                ),
            ),
            authorizer=_authorize_secret_remove,
            decision=_decide_secret_remove,
            emitted_message_names=(INSTANCE_SECRET_BINDING_REMOVED_NAME,),
        ),
        *run_manifest_command_definitions(),
    )


def core_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        *context_provisioning_message_definitions(),
        MessageDefinition(
            name=SETUP_PHASE_CHANGED_NAME,
            scope=MessageScope.INSTANCE,
            payload=SetupPhaseChanged,
            schema_version=SchemaVersion(1),
            reducer=refuse_instance_object_fact_reducer,
        ),
        MessageDefinition(
            name=INSTANCE_SETTINGS_CHANGED_NAME,
            scope=MessageScope.INSTANCE,
            payload=InstanceSettingsChanged,
            schema_version=SchemaVersion(1),
            reducer=refuse_instance_object_fact_reducer,
        ),
        MessageDefinition(
            name=INSTANCE_SECRET_BINDING_SET_NAME,
            scope=MessageScope.INSTANCE,
            payload=InstanceSecretBindingSet,
            schema_version=SchemaVersion(1),
            reducer=refuse_instance_object_fact_reducer,
        ),
        MessageDefinition(
            name=INSTANCE_SECRET_BINDING_REMOVED_NAME,
            scope=MessageScope.INSTANCE,
            payload=InstanceSecretBindingRemoved,
            schema_version=SchemaVersion(1),
            reducer=refuse_instance_object_fact_reducer,
        ),
        *run_manifest_message_definitions(reduce_instance_observation_only),
    )


__all__ = ["core_command_definitions", "core_message_definitions"]
