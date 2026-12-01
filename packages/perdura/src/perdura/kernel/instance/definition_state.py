"""Instance registry state selectors and Message reducers."""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.gateways import (
    InstanceGatewayState,
    reduce_gateway_message,
)
from perdura.kernel.instance.plugin_messages import reduce_instance_plugin_message
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.instance.settings import (
    reduce_instance_secret_binding_removed,
    reduce_instance_secret_binding_set,
    reduce_instance_settings_changed,
)
from perdura.kernel.instance.settings_models import (
    InstanceSecretBindingRemoved,
    InstanceSecretBindingSet,
    InstanceSettingsChanged,
    InstanceSettingsState,
)
from perdura.kernel.instance.setup import (
    InstanceSetupState,
    SetupPhaseChanged,
    reduce_setup_phase_changed,
)
from perdura.kernel.instance.webhooks import (
    InstanceWebhookState,
    reduce_webhook_message,
)
from perdura.kernel.resource.messages import reduce_resource_message
from perdura.kernel.resource.models import ResourceScope, ResourceState
from pydantic import BaseModel


def instance_state(state: BaseModel, *, location: str) -> InstanceState:
    return require_closed_frozen_model_instance(
        state,
        model_type=InstanceState,
        location=location,
    )


def _replace_instance_slice(
    state: InstanceState,
    *,
    setup: InstanceSetupState,
    settings: InstanceSettingsState,
    plugins: InstancePluginState,
    gateways: InstanceGatewayState,
    webhooks: InstanceWebhookState,
    resources: ResourceState,
) -> InstanceState:
    return state.model_copy(
        update={
            "setup": setup,
            "settings": settings,
            "plugins": plugins,
            "gateways": gateways,
            "webhooks": webhooks,
            "resources": resources,
        }
    )


def reduce_setup(state: BaseModel, message: Message) -> BaseModel:
    validated_state = instance_state(state, location="setup reducer state")
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=SetupPhaseChanged,
        location="setup reducer Message.data",
    )
    reduced_setup = reduce_setup_phase_changed(validated_state.setup, payload)
    return _replace_instance_slice(
        validated_state,
        setup=reduced_setup,
        settings=validated_state.settings,
        plugins=validated_state.plugins,
        gateways=validated_state.gateways,
        webhooks=validated_state.webhooks,
        resources=validated_state.resources,
    )


def reduce_settings(state: BaseModel, message: Message) -> BaseModel:
    validated_state = instance_state(state, location="settings reducer state")
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=InstanceSettingsChanged,
        location="settings reducer Message.data",
    )
    reduced_settings = reduce_instance_settings_changed(
        validated_state.settings, payload, message_id=message.meta.id
    )
    return _with_settings(validated_state, reduced_settings)


def reduce_secret_set(state: BaseModel, message: Message) -> BaseModel:
    validated_state = instance_state(state, location="secret set reducer state")
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=InstanceSecretBindingSet,
        location="secret set reducer Message.data",
    )
    reduced_settings = reduce_instance_secret_binding_set(
        validated_state.settings,
        payload,
    )
    return _with_settings(validated_state, reduced_settings)


def reduce_secret_remove(state: BaseModel, message: Message) -> BaseModel:
    validated_state = instance_state(state, location="secret removal reducer state")
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=InstanceSecretBindingRemoved,
        location="secret removal reducer Message.data",
    )
    reduced_settings = reduce_instance_secret_binding_removed(
        validated_state.settings,
        payload,
    )
    return _with_settings(validated_state, reduced_settings)


def _with_settings(
    state: InstanceState,
    settings: InstanceSettingsState,
) -> InstanceState:
    return _replace_instance_slice(
        state,
        setup=state.setup,
        settings=settings,
        plugins=state.plugins,
        gateways=state.gateways,
        webhooks=state.webhooks,
        resources=state.resources,
    )


def reduce_webhooks(state: BaseModel, message: Message) -> BaseModel:
    validated_state = instance_state(state, location="Webhook reducer state")
    reduced_webhooks = reduce_webhook_message(validated_state.webhooks, message)
    return _replace_instance_slice(
        validated_state,
        setup=validated_state.setup,
        settings=validated_state.settings,
        plugins=validated_state.plugins,
        gateways=validated_state.gateways,
        webhooks=reduced_webhooks,
        resources=validated_state.resources,
    )


def reduce_gateways(state: BaseModel, message: Message) -> BaseModel:
    validated_state = instance_state(state, location="Gateway reducer state")
    reduced_gateways = reduce_gateway_message(validated_state.gateways, message)
    return _replace_instance_slice(
        validated_state,
        setup=validated_state.setup,
        settings=validated_state.settings,
        plugins=validated_state.plugins,
        gateways=reduced_gateways,
        webhooks=validated_state.webhooks,
        resources=validated_state.resources,
    )


def select_plugins(state: BaseModel) -> InstancePluginState:
    return instance_state(state, location="Plugin state selector").plugins


def reduce_plugins(state: BaseModel, message: Message) -> BaseModel:
    validated_state = instance_state(state, location="Plugin reducer state")
    reduced_plugins = reduce_instance_plugin_message(validated_state.plugins, message)
    return _replace_instance_slice(
        validated_state,
        setup=validated_state.setup,
        settings=validated_state.settings,
        plugins=reduced_plugins,
        gateways=validated_state.gateways,
        webhooks=validated_state.webhooks,
        resources=validated_state.resources,
    )


def select_resources(state: BaseModel, scope: ResourceScope) -> ResourceState:
    if scope is not ResourceScope.INSTANCE:
        raise ValueError(
            f"instance resource selector requires INSTANCE scope; scope={scope.value!r}"
        )
    return instance_state(state, location="Resource state selector").resources


def reduce_resources(state: BaseModel, message: Message) -> BaseModel:
    validated_state = instance_state(state, location="Resource reducer state")
    resources = reduce_resource_message(validated_state.resources, message)
    return _replace_instance_slice(
        validated_state,
        setup=validated_state.setup,
        settings=validated_state.settings,
        plugins=validated_state.plugins,
        gateways=validated_state.gateways,
        webhooks=validated_state.webhooks,
        resources=resources,
    )


def reduce_instance_observation_only(state: BaseModel, message: Message) -> BaseModel:
    """Validate one Message whose entire domain fact is its own payload.

    Like the Job-scope reducer of the same shape, this one materializes
    nothing at all; the batch's own `log_position` advance is the whole state
    effect of committing such a Message.
    """

    del message
    return instance_state(state, location="instance observation-only reducer state")


__all__ = [
    "instance_state",
    "reduce_gateways",
    "reduce_instance_observation_only",
    "reduce_plugins",
    "reduce_resources",
    "reduce_secret_remove",
    "reduce_secret_set",
    "reduce_settings",
    "reduce_setup",
    "reduce_webhooks",
    "select_plugins",
    "select_resources",
]
