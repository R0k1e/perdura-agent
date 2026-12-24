"""What one committed Instance fact changes: one Instance object.

Each core Instance fact names the one top-level object of `InstanceState` it
changes and the pure function that gives that object its next value. The
Instance writer applies these to the objects a Command's facts name, writes
the rows of exactly those objects, and installs them in the in-process state.
A fact without an entry changes nothing but the log.
"""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningIntent,
    acknowledge_context_ready,
    admit_context_intent,
    mark_contexts_deleted,
    mark_contexts_deleting,
)
from perdura.kernel.instance.context_provisioning_definitions import (
    CONTEXT_PROVISIONING,
    CONTEXT_READY,
    CONTEXTS_DELETED,
    CONTEXTS_DELETING,
    ContextReadyAcknowledged,
    ContextsDeleted,
    ContextsDeletionMarked,
)
from perdura.kernel.instance.dashboard_seen import (
    DASHBOARD_SEEN_RECORDED,
    DashboardSeenRecorded,
    InstanceDashboardSeenState,
    reduce_dashboard_seen,
)
from perdura.kernel.instance.definition_gateway_profile_generations import (
    gateway_runtime_message_definitions,
)
from perdura.kernel.instance.definition_im_discovery import (
    im_discovery_message_definitions,
)
from perdura.kernel.instance.definition_webhooks import webhook_message_definitions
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
    InstanceGatewayState,
    reduce_gateway_message,
)
from perdura.kernel.instance.im_discovery import reduce_im_discovery_message
from perdura.kernel.instance.plugin_messages import (
    INSTANCE_PLUGIN_PAYLOADS,
    reduce_instance_plugin_message,
)
from perdura.kernel.instance.settings import (
    reduce_instance_secret_binding_removed,
    reduce_instance_secret_binding_set,
    reduce_instance_settings_changed,
)
from perdura.kernel.instance.settings_models import (
    INSTANCE_SECRET_BINDING_REMOVED_NAME,
    INSTANCE_SECRET_BINDING_SET_NAME,
    INSTANCE_SETTINGS_CHANGED_NAME,
    InstanceSecretBindingRemoved,
    InstanceSecretBindingSet,
    InstanceSettingsChanged,
    InstanceSettingsState,
)
from perdura.kernel.instance.setup import (
    SETUP_PHASE_CHANGED_NAME,
    InstanceSetupState,
    SetupPhaseChanged,
    reduce_setup_phase_changed,
)
from perdura.kernel.instance.webhooks import (
    InstanceWebhookState,
    reduce_webhook_message,
)
from perdura.kernel.resource.messages import (
    reduce_resource_message,
    resource_registered_name,
    resource_removed_name,
)
from perdura.kernel.resource.models import ResourceScope
from pydantic import BaseModel

type ObjectTransition = Callable[[BaseModel, Message], BaseModel]


def _payload[PayloadT: BaseModel](message: Message, model: type[PayloadT]) -> PayloadT:
    return require_closed_frozen_model_instance(
        message.data,
        model_type=model,
        location=f"instance transition {message.meta.name} payload",
    )


def _object[ObjectT: BaseModel](current: BaseModel, model: type[ObjectT]) -> ObjectT:
    if not isinstance(current, model):
        raise TypeError(
            "Instance transition received the wrong object; "
            f"expected={model.__name__} actual={type(current).__name__}"
        )
    return current


def _directory(current: BaseModel) -> ContextDirectory:
    return _object(current, ContextDirectory)


def _provisioning(current: BaseModel, message: Message) -> BaseModel:
    return admit_context_intent(
        _directory(current),
        _payload(message, ContextProvisioningIntent),
        message.meta.id,
    )


def _ready(current: BaseModel, message: Message) -> BaseModel:
    payload = _payload(message, ContextReadyAcknowledged)
    return acknowledge_context_ready(
        _directory(current),
        payload.context_id,
        payload.provisioning_message_id,
        payload.opened_message_id,
    )


def _deleting(current: BaseModel, message: Message) -> BaseModel:
    payload = _payload(message, ContextsDeletionMarked)
    return mark_contexts_deleting(_directory(current), payload.context_ids)


def _deleted(current: BaseModel, message: Message) -> BaseModel:
    payload = _payload(message, ContextsDeleted)
    return mark_contexts_deleted(
        _directory(current), payload.context_ids, payload.deleted_at
    )


def _setup(current: BaseModel, message: Message) -> BaseModel:
    return reduce_setup_phase_changed(
        _object(current, InstanceSetupState), _payload(message, SetupPhaseChanged)
    )


def _settings(current: BaseModel, message: Message) -> BaseModel:
    return reduce_instance_settings_changed(
        _object(current, InstanceSettingsState),
        _payload(message, InstanceSettingsChanged),
        message_id=message.meta.id,
    )


def _secret_set(current: BaseModel, message: Message) -> BaseModel:
    return reduce_instance_secret_binding_set(
        _object(current, InstanceSettingsState),
        _payload(message, InstanceSecretBindingSet),
    )


def _secret_removed(current: BaseModel, message: Message) -> BaseModel:
    return reduce_instance_secret_binding_removed(
        _object(current, InstanceSettingsState),
        _payload(message, InstanceSecretBindingRemoved),
    )


def _dashboard_seen(current: BaseModel, message: Message) -> BaseModel:
    return reduce_dashboard_seen(
        _object(current, InstanceDashboardSeenState),
        _payload(message, DashboardSeenRecorded),
    )


def _gateways(current: BaseModel, message: Message) -> BaseModel:
    return reduce_gateway_message(_object(current, InstanceGatewayState), message)


def _im_discovery(current: BaseModel, message: Message) -> BaseModel:
    return reduce_im_discovery_message(_object(current, InstanceGatewayState), message)


def _webhooks(current: BaseModel, message: Message) -> BaseModel:
    return reduce_webhook_message(_object(current, InstanceWebhookState), message)


_GATEWAY_FACTS = (
    GATEWAY_PROFILE_REGISTERED,
    GATEWAY_PROFILE_REMOVED,
    GATEWAY_SESSION_REGISTERED,
    GATEWAY_SESSION_UPDATED,
    GATEWAY_SESSION_REMOVED,
    EMAIL_CONNECTION_REGISTERED,
    EMAIL_CONNECTION_REMOVED,
    EMAIL_BINDING_SET,
    EMAIL_BINDING_REMOVED,
    *(definition.name for definition in gateway_runtime_message_definitions()),
)

INSTANCE_TRANSITIONS: dict[MessageName, tuple[str, ObjectTransition]] = {
    CONTEXT_PROVISIONING: ("contexts", _provisioning),
    CONTEXT_READY: ("contexts", _ready),
    CONTEXTS_DELETING: ("contexts", _deleting),
    CONTEXTS_DELETED: ("contexts", _deleted),
    SETUP_PHASE_CHANGED_NAME: ("setup", _setup),
    INSTANCE_SETTINGS_CHANGED_NAME: ("settings", _settings),
    INSTANCE_SECRET_BINDING_SET_NAME: ("settings", _secret_set),
    INSTANCE_SECRET_BINDING_REMOVED_NAME: ("settings", _secret_removed),
    DASHBOARD_SEEN_RECORDED: ("dashboard_seen", _dashboard_seen),
    **{name: ("gateways", _gateways) for name in _GATEWAY_FACTS},
    **{
        definition.name: ("gateways", _im_discovery)
        for definition in im_discovery_message_definitions()
    },
    **{
        definition.name: ("webhooks", _webhooks)
        for definition in webhook_message_definitions()
    },
    **{
        name: ("plugins", reduce_instance_plugin_message)
        for name, _payload_model in INSTANCE_PLUGIN_PAYLOADS
    },
    resource_registered_name(ResourceScope.INSTANCE): (
        "resources",
        reduce_resource_message,
    ),
    resource_removed_name(ResourceScope.INSTANCE): (
        "resources",
        reduce_resource_message,
    ),
}


def apply_instance_fact(state: InstanceState, message: Message) -> InstanceState:
    """The state one core Instance fact leaves, with only its object replaced."""

    transition = INSTANCE_TRANSITIONS.get(message.meta.name)
    if transition is None:
        raise ValueError(
            f"No Instance object transition is declared; name={message.meta.name!r}"
        )
    field, apply = transition
    return state.model_copy(update={field: apply(getattr(state, field), message)})


__all__ = ["INSTANCE_TRANSITIONS", "ObjectTransition", "apply_instance_fact"]
