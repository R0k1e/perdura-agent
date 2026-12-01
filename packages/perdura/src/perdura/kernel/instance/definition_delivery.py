"""Gateway-session and webhook-delivery registry definitions."""

from __future__ import annotations

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageReducer,
    MessageScope,
)
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.instance.definition_gateway_profile_generations import (
    gateway_runtime_command_definitions,
    gateway_runtime_message_definitions,
)
from perdura.kernel.instance.definition_im_discovery import (
    im_discovery_command_definitions,
    im_discovery_message_definitions,
)
from perdura.kernel.instance.definition_state import (
    instance_state,
    reduce_gateways,
)
from perdura.kernel.instance.definition_webhooks import (
    webhook_command_definitions,
    webhook_message_definitions,
)
from perdura.kernel.instance.gateways import (
    EMAIL_BINDING_REMOVED,
    EMAIL_BINDING_SET,
    EMAIL_CONNECTION_REGISTERED,
    EMAIL_CONNECTION_REMOVED,
    GATEWAY_PROFILE_REGISTERED,
    GATEWAY_PROFILE_REMOVED,
    GATEWAY_SESSION_REGISTERED,
    GATEWAY_SESSION_REMOVED,
    GATEWAY_SESSION_UPDATED,
    REGISTER_EMAIL_CONNECTION,
    REGISTER_GATEWAY_PROFILE,
    REGISTER_GATEWAY_SESSION,
    REMOVE_EMAIL_BINDING,
    REMOVE_EMAIL_CONNECTION,
    REMOVE_GATEWAY_PROFILE,
    REMOVE_GATEWAY_SESSION,
    SET_EMAIL_BINDING,
    UPDATE_GATEWAY_SESSION,
    EmailBindingRemoved,
    EmailBindingSet,
    EmailConnectionRegistered,
    EmailConnectionRemoved,
    GatewayProfileRegistered,
    GatewayProfileRemoved,
    GatewaySessionRegistered,
    GatewaySessionRemoved,
    GatewaySessionUpdated,
    RegisterEmailConnection,
    RegisterGatewayProfile,
    RegisterGatewaySession,
    RemoveEmailBinding,
    RemoveEmailConnection,
    RemoveGatewayProfile,
    RemoveGatewaySession,
    SetEmailBinding,
    UpdateGatewaySession,
    decide_register_email_connection,
    decide_register_gateway_profile,
    decide_register_gateway_session,
    decide_remove_email_binding,
    decide_remove_email_connection,
    decide_remove_gateway_profile,
    decide_remove_gateway_session,
    decide_set_email_binding,
    decide_update_gateway_session,
)
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandAuthorizer,
    CommandDecision,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import CommandName, SchemaVersion
from pydantic import BaseModel


def _register_gateway_session(data: BaseModel) -> RegisterGatewaySession:
    return require_closed_frozen_model_instance(
        data,
        model_type=RegisterGatewaySession,
        location="instance definitions RegisterGatewaySession",
    )


def _update_gateway_session(data: BaseModel) -> UpdateGatewaySession:
    return require_closed_frozen_model_instance(
        data,
        model_type=UpdateGatewaySession,
        location="instance definitions UpdateGatewaySession",
    )


def _register_gateway_profile(data: BaseModel) -> RegisterGatewayProfile:
    return require_closed_frozen_model_instance(
        data,
        model_type=RegisterGatewayProfile,
        location="instance definitions RegisterGatewayProfile",
    )


def _remove_gateway_profile(data: BaseModel) -> RemoveGatewayProfile:
    return require_closed_frozen_model_instance(
        data,
        model_type=RemoveGatewayProfile,
        location="instance definitions RemoveGatewayProfile",
    )


def _register_email_connection(data: BaseModel) -> RegisterEmailConnection:
    return require_closed_frozen_model_instance(
        data,
        model_type=RegisterEmailConnection,
        location="instance definitions RegisterEmailConnection",
    )


def _remove_email_connection(data: BaseModel) -> RemoveEmailConnection:
    return require_closed_frozen_model_instance(
        data,
        model_type=RemoveEmailConnection,
        location="instance definitions RemoveEmailConnection",
    )


def _set_email_binding(data: BaseModel) -> SetEmailBinding:
    return require_closed_frozen_model_instance(
        data,
        model_type=SetEmailBinding,
        location="instance definitions SetEmailBinding",
    )


def _remove_email_binding(data: BaseModel) -> RemoveEmailBinding:
    return require_closed_frozen_model_instance(
        data,
        model_type=RemoveEmailBinding,
        location="instance definitions RemoveEmailBinding",
    )


def _remove_gateway_session(data: BaseModel) -> RemoveGatewaySession:
    return require_closed_frozen_model_instance(
        data,
        model_type=RemoveGatewaySession,
        location="instance definitions RemoveGatewaySession",
    )


def _authorize_gateway_register(data: BaseModel, state: BaseModel) -> bool:
    command = _register_gateway_session(data)
    gateways = instance_state(
        state, location="gateway session registration authorizer state"
    ).gateways
    return gateways.session(command.session.session_id) is None


def _authorize_profile_register(data: BaseModel, state: BaseModel) -> bool:
    command = _register_gateway_profile(data)
    return (
        instance_state(
            state, location="gateway profile registration authorizer state"
        ).gateways.profile(command.profile.profile_id)
        is None
    )


def _authorize_profile_remove(data: BaseModel, state: BaseModel) -> bool:
    command = _remove_gateway_profile(data)
    gateways = instance_state(
        state, location="gateway profile removal authorizer state"
    ).gateways
    return gateways.profile(command.profile_id) is not None and not any(
        item.profile_id == command.profile_id for item in gateways.sessions
    )


def _authorize_email_register(data: BaseModel, state: BaseModel) -> bool:
    command = _register_email_connection(data)
    return (
        instance_state(
            state, location="email registration authorizer state"
        ).gateways.email_connection(command.connection.connection_id)
        is None
    )


def _authorize_email_remove(data: BaseModel, state: BaseModel) -> bool:
    command = _remove_email_connection(data)
    gateways = instance_state(state, location="email removal authorizer state").gateways
    return gateways.email_connection(command.connection_id) is not None and not any(
        item.connection_id == command.connection_id for item in gateways.email_bindings
    )


def _authorize_binding_set(data: BaseModel, state: BaseModel) -> bool:
    command = _set_email_binding(data)
    return (
        instance_state(
            state, location="email binding authorizer state"
        ).gateways.email_connection(command.binding.connection_id)
        is not None
    )


def _authorize_binding_remove(data: BaseModel, state: BaseModel) -> bool:
    command = _remove_email_binding(data)
    return (
        instance_state(
            state, location="email binding removal authorizer state"
        ).gateways.email_binding(command.binding_id)
        is not None
    )


def _authorize_gateway_remove(data: BaseModel, state: BaseModel) -> bool:
    command = _remove_gateway_session(data)
    gateways = instance_state(
        state, location="gateway session removal authorizer state"
    ).gateways
    return gateways.session(command.session_id) is not None


def _authorize_gateway_update(data: BaseModel, state: BaseModel) -> bool:
    command = _update_gateway_session(data)
    gateways = instance_state(
        state, location="gateway session update authorizer state"
    ).gateways
    existing = gateways.session(command.session.session_id)
    return existing is not None and (
        existing.profile_id == command.session.profile_id
        and existing.platform == command.session.platform
        and existing.connection_name == command.session.connection_name
    )


def _decide_gateway_register(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    command = _register_gateway_session(data)
    gateways = instance_state(
        state, location="gateway session registration decision state"
    ).gateways
    return (decide_register_gateway_session(command, gateways),)


def _decide_profile_register(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    return (
        decide_register_gateway_profile(
            _register_gateway_profile(data),
            instance_state(
                state, location="gateway profile registration decision state"
            ).gateways,
        ),
    )


def _decide_profile_remove(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    return (
        decide_remove_gateway_profile(
            _remove_gateway_profile(data),
            instance_state(
                state, location="gateway profile removal decision state"
            ).gateways,
        ),
    )


def _decide_email_register(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    return (
        decide_register_email_connection(
            _register_email_connection(data),
            instance_state(
                state, location="email registration decision state"
            ).gateways,
        ),
    )


def _decide_email_remove(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    return (
        decide_remove_email_connection(
            _remove_email_connection(data),
            instance_state(state, location="email removal decision state").gateways,
        ),
    )


def _decide_binding_set(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    return (
        decide_set_email_binding(
            _set_email_binding(data),
            instance_state(state, location="email binding decision state").gateways,
        ),
    )


def _decide_binding_remove(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    return (
        decide_remove_email_binding(
            _remove_email_binding(data),
            instance_state(
                state, location="email binding removal decision state"
            ).gateways,
        ),
    )


def _decide_gateway_remove(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    command = _remove_gateway_session(data)
    gateways = instance_state(
        state, location="gateway session removal decision state"
    ).gateways
    return (decide_remove_gateway_session(command, gateways),)


def _decide_gateway_update(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    command = _update_gateway_session(data)
    gateways = instance_state(
        state, location="gateway session update decision state"
    ).gateways
    return (decide_update_gateway_session(command, gateways),)


def delivery_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        _command_definition(
            name=REGISTER_GATEWAY_PROFILE,
            input_model=RegisterGatewayProfile,
            authorizer=_authorize_profile_register,
            decision=_decide_profile_register,
            emitted=GATEWAY_PROFILE_REGISTERED,
        ),
        _command_definition(
            name=REMOVE_GATEWAY_PROFILE,
            input_model=RemoveGatewayProfile,
            authorizer=_authorize_profile_remove,
            decision=_decide_profile_remove,
            emitted=GATEWAY_PROFILE_REMOVED,
        ),
        _command_definition(
            name=REGISTER_GATEWAY_SESSION,
            input_model=RegisterGatewaySession,
            authorizer=_authorize_gateway_register,
            decision=_decide_gateway_register,
            emitted=GATEWAY_SESSION_REGISTERED,
        ),
        _command_definition(
            name=UPDATE_GATEWAY_SESSION,
            input_model=UpdateGatewaySession,
            authorizer=_authorize_gateway_update,
            decision=_decide_gateway_update,
            emitted=GATEWAY_SESSION_UPDATED,
        ),
        _command_definition(
            name=REMOVE_GATEWAY_SESSION,
            input_model=RemoveGatewaySession,
            authorizer=_authorize_gateway_remove,
            decision=_decide_gateway_remove,
            emitted=GATEWAY_SESSION_REMOVED,
        ),
        *gateway_runtime_command_definitions(),
        _command_definition(
            name=REGISTER_EMAIL_CONNECTION,
            input_model=RegisterEmailConnection,
            authorizer=_authorize_email_register,
            decision=_decide_email_register,
            emitted=EMAIL_CONNECTION_REGISTERED,
        ),
        _command_definition(
            name=REMOVE_EMAIL_CONNECTION,
            input_model=RemoveEmailConnection,
            authorizer=_authorize_email_remove,
            decision=_decide_email_remove,
            emitted=EMAIL_CONNECTION_REMOVED,
        ),
        _command_definition(
            name=SET_EMAIL_BINDING,
            input_model=SetEmailBinding,
            authorizer=_authorize_binding_set,
            decision=_decide_binding_set,
            emitted=EMAIL_BINDING_SET,
        ),
        _command_definition(
            name=REMOVE_EMAIL_BINDING,
            input_model=RemoveEmailBinding,
            authorizer=_authorize_binding_remove,
            decision=_decide_binding_remove,
            emitted=EMAIL_BINDING_REMOVED,
        ),
        *webhook_command_definitions(),
        *im_discovery_command_definitions(),
    )


def _command_definition(
    *,
    name: CommandName,
    input_model: type[BaseModel],
    authorizer: CommandAuthorizer,
    decision: CommandDecision,
    emitted: MessageName,
) -> CommandDefinition:
    return CommandDefinition(
        name=name,
        actor_scope=ActorScope.INSTANCE,
        input_model=input_model,
        fingerprint_projector=default_fingerprint_projector(input_model),
        authorizer=authorizer,
        decision=decision,
        emitted_message_names=(emitted,),
    )


def delivery_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        *im_discovery_message_definitions(),
        _message_definition(
            GATEWAY_PROFILE_REGISTERED, GatewayProfileRegistered, reduce_gateways
        ),
        _message_definition(
            GATEWAY_PROFILE_REMOVED, GatewayProfileRemoved, reduce_gateways
        ),
        *gateway_runtime_message_definitions(),
        _message_definition(
            GATEWAY_SESSION_REGISTERED, GatewaySessionRegistered, reduce_gateways
        ),
        _message_definition(
            GATEWAY_SESSION_UPDATED, GatewaySessionUpdated, reduce_gateways
        ),
        _message_definition(
            GATEWAY_SESSION_REMOVED, GatewaySessionRemoved, reduce_gateways
        ),
        _message_definition(
            EMAIL_CONNECTION_REGISTERED, EmailConnectionRegistered, reduce_gateways
        ),
        _message_definition(
            EMAIL_CONNECTION_REMOVED, EmailConnectionRemoved, reduce_gateways
        ),
        _message_definition(EMAIL_BINDING_SET, EmailBindingSet, reduce_gateways),
        _message_definition(
            EMAIL_BINDING_REMOVED, EmailBindingRemoved, reduce_gateways
        ),
        *webhook_message_definitions(),
    )


def _message_definition(
    name: MessageName,
    payload: type[BaseModel],
    reducer: MessageReducer,
) -> MessageDefinition:
    return MessageDefinition(
        name=name,
        scope=MessageScope.INSTANCE,
        payload=payload,
        schema_version=SchemaVersion(1),
        reducer=reducer,
    )


__all__ = ["delivery_command_definitions", "delivery_message_definitions"]
