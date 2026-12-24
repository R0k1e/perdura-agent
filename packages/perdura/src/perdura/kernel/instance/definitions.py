"""Every Instance Command and every fact the Instance log holds.

A Command is one function that writes rows and states its facts in one
`InstanceTransaction`. A fact is a declared payload; nothing folds it, because
the rows are the state.
"""

from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.instance import context_provisioning_commands as contexts
from perdura.kernel.instance import dashboard_seen as seen
from perdura.kernel.instance import gateway_profile_generations as generations
from perdura.kernel.instance import (
    gateways,
    resources,
    run_manifest,
    settings,
    setup,
    webhooks,
)
from perdura.kernel.instance import im_discovery as im
from perdura.kernel.instance import plugin_commands as plugins
from perdura.kernel.instance import plugin_messages as plugin_facts
from perdura.kernel.instance import settings_models as models
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.instance.rows import InstanceTransaction
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.kernel.resource import commands as resource_commands
from perdura.kernel.resource.messages import (
    INSTANCE_RESOURCE_REGISTERED,
    INSTANCE_RESOURCE_REMOVED,
    ResourceRegistered,
    ResourceRemoved,
)
from perdura.primitive.identities import CommandName, SchemaVersion
from pydantic import BaseModel


def _content_whatever_caused_it(data: BaseModel) -> object:
    return data.model_dump(
        mode="json", exclude={"message_id", "occurred_at", "caused_by"}
    )


INSTANCE_COMMANDS: dict[CommandName, RowCommand[InstanceTransaction]] = {
    contexts.PROVISION_CONTEXT: row_command(
        contexts.ProvisionContext,
        contexts.provision_context,
        lambda data: data.intent.model_dump(mode="json"),
    ),
    contexts.ACKNOWLEDGE_CONTEXT: row_command(
        contexts.AcknowledgeContext, contexts.acknowledge_context
    ),
    contexts.MARK_CONTEXTS_DELETING: row_command(
        contexts.MarkContextsDeleting, contexts.mark_contexts_deleting
    ),
    contexts.MARK_CONTEXTS_DELETED: row_command(
        contexts.MarkContextsDeleted, contexts.mark_contexts_deleted
    ),
    setup.CHANGE_SETUP_PHASE_NAME: row_command(
        setup.ChangeSetupPhase, setup.change_setup_phase
    ),
    models.CHANGE_INSTANCE_SETTINGS_NAME: row_command(
        models.ChangeInstanceSettings,
        settings.change_instance_settings,
        _content_whatever_caused_it,
    ),
    models.SET_INSTANCE_SECRET_BINDING_NAME: row_command(
        models.SetInstanceSecretBinding,
        settings.set_instance_secret_binding,
        _content_whatever_caused_it,
    ),
    models.REMOVE_INSTANCE_SECRET_BINDING_NAME: row_command(
        models.RemoveInstanceSecretBinding,
        settings.remove_instance_secret_binding,
        _content_whatever_caused_it,
    ),
    run_manifest.RECORD_RUN_MANIFEST: row_command(
        run_manifest.RecordRunManifest, run_manifest.record_run_manifest
    ),
    seen.RECORD_DASHBOARD_SEEN: row_command(
        seen.RecordDashboardSeen, seen.record_dashboard_seen
    ),
    plugins.ADMIT_INSTANCE_PLUGIN: row_command(
        plugins.AdmitInstancePlugin, plugins.admit_instance_plugin
    ),
    plugins.REMOVE_INSTANCE_PLUGIN: row_command(
        plugins.RemoveInstancePlugin, plugins.remove_instance_plugin
    ),
    plugins.BIND_INSTANCE_PLUGIN: row_command(
        plugins.BindInstancePlugin, plugins.bind_instance_plugin
    ),
    plugins.UNBIND_INSTANCE_PLUGIN: row_command(
        plugins.UnbindInstancePlugin, plugins.unbind_instance_plugin
    ),
    plugins.CONFIGURE_INSTANCE_PLUGIN: row_command(
        plugins.ConfigureInstancePlugin, plugins.configure_instance_plugin
    ),
    plugins.SELECT_INSTANCE_PLUGIN: row_command(
        plugins.SelectInstancePlugin, plugins.select_instance_plugin
    ),
    plugins.ACTIVATE_INSTANCE_PLUGIN: row_command(
        plugins.ActivateInstancePlugin, plugins.activate_instance_plugin
    ),
    plugins.FAIL_INSTANCE_PLUGIN_ACTIVATION: row_command(
        plugins.FailInstancePluginActivation, plugins.fail_instance_plugin_activation
    ),
    resource_commands.REGISTER_INSTANCE_RESOURCE: row_command(
        resource_commands.RegisterResource, resources.register_resource
    ),
    resource_commands.REMOVE_INSTANCE_RESOURCE: row_command(
        resource_commands.RemoveResource, resources.remove_resource
    ),
    gateways.REGISTER_GATEWAY_PROFILE: row_command(
        gateways.RegisterGatewayProfile, gateways.register_gateway_profile
    ),
    gateways.REMOVE_GATEWAY_PROFILE: row_command(
        gateways.RemoveGatewayProfile, gateways.remove_gateway_profile
    ),
    gateways.REGISTER_GATEWAY_SESSION: row_command(
        gateways.RegisterGatewaySession, gateways.register_gateway_session
    ),
    gateways.UPDATE_GATEWAY_SESSION: row_command(
        gateways.UpdateGatewaySession, gateways.update_gateway_session
    ),
    gateways.REMOVE_GATEWAY_SESSION: row_command(
        gateways.RemoveGatewaySession, gateways.remove_gateway_session
    ),
    generations.MARK_GATEWAY_PROFILE_RUNTIME_FAILED: row_command(
        generations.MarkGatewayProfileRuntimeFailed,
        gateways.mark_gateway_profile_runtime_failed,
    ),
    generations.MARK_GATEWAY_PROFILE_RUNTIME_READY: row_command(
        generations.MarkGatewayProfileRuntimeReady,
        gateways.mark_gateway_profile_runtime_ready,
    ),
    generations.MARK_GATEWAY_PROFILE_RUNTIME_STOPPED: row_command(
        generations.MarkGatewayProfileRuntimeStopped,
        gateways.mark_gateway_profile_runtime_stopped,
    ),
    gateways.REGISTER_EMAIL_CONNECTION: row_command(
        gateways.RegisterEmailConnection, gateways.register_email_connection
    ),
    gateways.REMOVE_EMAIL_CONNECTION: row_command(
        gateways.RemoveEmailConnection, gateways.remove_email_connection
    ),
    gateways.SET_EMAIL_BINDING: row_command(
        gateways.SetEmailBinding, gateways.set_email_binding
    ),
    gateways.REMOVE_EMAIL_BINDING: row_command(
        gateways.RemoveEmailBinding, gateways.remove_email_binding
    ),
    im.RESERVE_IM_DISCOVERY: row_command(
        im.ReserveIMDiscovery, im.reserve_im_discovery
    ),
    im.RETAIN_IM_DISCOVERY: row_command(im.RetainIMDiscovery, im.retain_im_discovery),
    im.CONSUME_IM_DISCOVERY: row_command(
        im.ConsumeIMDiscovery, im.consume_im_discovery
    ),
    im.DISCARD_IM_DISCOVERY: row_command(
        im.DiscardIMDiscovery, im.discard_im_discovery
    ),
    webhooks.REGISTER_WEBHOOK_ENDPOINT: row_command(
        webhooks.RegisterWebhookEndpoint, webhooks.register_webhook_endpoint
    ),
    webhooks.REMOVE_WEBHOOK_ENDPOINT: row_command(
        webhooks.RemoveWebhookEndpoint, webhooks.remove_webhook_endpoint
    ),
    webhooks.RECEIVE_WEBHOOK_DELIVERY: row_command(
        webhooks.ReceiveWebhookDelivery, webhooks.receive_webhook_delivery
    ),
    webhooks.MARK_WEBHOOK_DELIVERY_ROUTED: row_command(
        webhooks.MarkWebhookDeliveryRouted, webhooks.mark_webhook_delivery_routed
    ),
    webhooks.RECORD_WEBHOOK_TARGET_OUTCOME: row_command(
        webhooks.RecordWebhookTargetOutcome, webhooks.record_webhook_target_outcome
    ),
    webhooks.ATTACH_WEBHOOK_EVENT_TARGET: row_command(
        webhooks.AttachWebhookEventTarget, webhooks.attach_webhook_event_target
    ),
    webhooks.DETACH_WEBHOOK_EVENT_TARGET: row_command(
        webhooks.DetachWebhookEventTarget, webhooks.detach_webhook_event_target
    ),
}

INSTANCE_FACTS: dict[MessageName, type[BaseModel]] = {
    contexts.CONTEXT_PROVISIONING: ContextProvisioningIntent,
    contexts.CONTEXT_READY: contexts.ContextReadyAcknowledged,
    contexts.CONTEXTS_DELETING: contexts.ContextsDeletionMarked,
    contexts.CONTEXTS_DELETED: contexts.ContextsDeleted,
    contexts.CONTEXT_TOMBSTONE: contexts.ContextTombstoned,
    setup.SETUP_PHASE_CHANGED_NAME: setup.SetupPhaseChanged,
    models.INSTANCE_SETTINGS_CHANGED_NAME: models.InstanceSettingsChanged,
    models.INSTANCE_SECRET_BINDING_SET_NAME: models.InstanceSecretBindingSet,
    models.INSTANCE_SECRET_BINDING_REMOVED_NAME: models.InstanceSecretBindingRemoved,
    run_manifest.RUN_MANIFEST_RECORDED_NAME: run_manifest.RunManifestRecorded,
    im.IM_DISCOVERY_RESERVED: im.IMDiscoveryReserved,
    im.IM_DISCOVERY_RETAINED: im.IMDiscoveryRetained,
    im.IM_DISCOVERY_CONSUMED: im.IMDiscoveryConsumed,
    im.IM_DISCOVERY_DISCARDED: im.IMDiscoveryDiscarded,
    gateways.GATEWAY_PROFILE_REGISTERED: gateways.GatewayProfileRegistered,
    gateways.GATEWAY_PROFILE_REMOVED: gateways.GatewayProfileRemoved,
    generations.GATEWAY_PROFILE_RUNTIME_FAILED: (
        generations.GatewayProfileRuntimeFailed
    ),
    generations.GATEWAY_PROFILE_RUNTIME_READY: (
        generations.GatewayProfileRuntimeReadyRecorded
    ),
    generations.GATEWAY_PROFILE_RUNTIME_STOPPED: (
        generations.GatewayProfileRuntimeStoppedRecorded
    ),
    gateways.GATEWAY_SESSION_REGISTERED: gateways.GatewaySessionRegistered,
    gateways.GATEWAY_SESSION_UPDATED: gateways.GatewaySessionUpdated,
    gateways.GATEWAY_SESSION_REMOVED: gateways.GatewaySessionRemoved,
    gateways.EMAIL_CONNECTION_REGISTERED: gateways.EmailConnectionRegistered,
    gateways.EMAIL_CONNECTION_REMOVED: gateways.EmailConnectionRemoved,
    gateways.EMAIL_BINDING_SET: gateways.EmailBindingSet,
    gateways.EMAIL_BINDING_REMOVED: gateways.EmailBindingRemoved,
    webhooks.WEBHOOK_ENDPOINT_REGISTERED: webhooks.WebhookEndpointRegistered,
    webhooks.WEBHOOK_ENDPOINT_REMOVED: webhooks.WebhookEndpointRemoved,
    webhooks.WEBHOOK_DELIVERY_RECEIVED: webhooks.WebhookDeliveryReceived,
    webhooks.WEBHOOK_DELIVERY_ROUTED: webhooks.WebhookDeliveryRouted,
    webhooks.WEBHOOK_TARGET_OUTCOME_RECORDED: webhooks.WebhookTargetOutcomeRecorded,
    webhooks.WEBHOOK_EVENT_TARGET_ATTACHED: webhooks.WebhookEventTargetAttached,
    webhooks.WEBHOOK_EVENT_TARGET_DETACHED: webhooks.WebhookEventTargetDetached,
    seen.DASHBOARD_SEEN_RECORDED: seen.DashboardSeenRecorded,
    plugin_facts.INSTANCE_PLUGIN_ADMITTED: plugin_facts.InstancePluginAdmitted,
    plugin_facts.INSTANCE_PLUGIN_REMOVED: plugin_facts.InstancePluginRemoved,
    plugin_facts.INSTANCE_PLUGIN_BOUND: plugin_facts.InstancePluginBound,
    plugin_facts.INSTANCE_PLUGIN_UNBOUND: plugin_facts.InstancePluginUnbound,
    plugin_facts.INSTANCE_PLUGIN_CONFIGURED: plugin_facts.InstancePluginConfigured,
    plugin_facts.INSTANCE_PLUGIN_SELECTED: plugin_facts.InstancePluginSelected,
    plugin_facts.INSTANCE_PLUGIN_ACTIVATED: plugin_facts.InstancePluginActivated,
    plugin_facts.INSTANCE_PLUGIN_ACTIVATION_FAILED: (
        plugin_facts.InstancePluginActivationFailed
    ),
    INSTANCE_RESOURCE_REGISTERED: ResourceRegistered,
    INSTANCE_RESOURCE_REMOVED: ResourceRemoved,
}


def _not_folded(state: BaseModel, message: Message) -> BaseModel:
    """The reducer every definition must name; the rows are the state."""

    del state
    raise RuntimeError(
        "An Instance fact is a record of what a Command wrote; nothing folds it; "
        f"message_name={message.meta.name!r}"
    )


def instance_message_definitions() -> tuple[MessageDefinition, ...]:
    """Every fact the Instance log holds, in one enumeration."""

    migrations = {
        run_manifest.RUN_MANIFEST_RECORDED_NAME: run_manifest.RUN_MANIFEST_MIGRATIONS
    }
    return tuple(
        MessageDefinition(
            name=name,
            scope=MessageScope.INSTANCE,
            payload=payload,
            schema_version=(
                migrations[name].current if name in migrations else SchemaVersion(1)
            ),
            reducer=_not_folded,
            migration_chain=migrations.get(name),
        )
        for name, payload in INSTANCE_FACTS.items()
    )


def build_instance_message_definitions() -> MessageDefinitionRegistry:
    """Build and close the exact Instance Message registry."""

    registry = MessageDefinitionRegistry()
    for definition in instance_message_definitions():
        registry.register(definition)
    registry.close()
    return registry


__all__ = [
    "INSTANCE_COMMANDS",
    "INSTANCE_FACTS",
    "build_instance_message_definitions",
    "instance_message_definitions",
]
