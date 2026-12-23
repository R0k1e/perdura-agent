"""Closed physical partition catalogs for materialized Actor current state."""

from enum import StrEnum, unique


@unique
class ActorStatePartition(StrEnum):
    INSTANCE_CONTEXT_PROVISIONING = "instance.context_directory_entry"
    INSTANCE_CONTEXT_ROOT = "instance.context_root"
    INSTANCE_DASHBOARD_SEEN = "instance.dashboard_seen"
    INSTANCE_SETUP = "instance.setup"
    INSTANCE_SETTINGS = "instance.settings"
    INSTANCE_SETTINGS_MODEL = "instance.settings_model"
    INSTANCE_SETTINGS_SECRET_BINDING = ".".join(("instance", "settings_secret_binding"))
    INSTANCE_PLUGIN_PACKAGE = "instance.plugin_package"
    INSTANCE_PLUGIN_BINDING = "instance.plugin_binding"
    INSTANCE_PLUGIN_CONFIGURATION = "instance.plugin_configuration"
    INSTANCE_PLUGIN_SELECTION = "instance.plugin_selection"
    INSTANCE_PLUGIN_ACTIVATION = "instance.plugin_activation"
    INSTANCE_IM_DISCOVERY = "instance.im_discovery"
    INSTANCE_GATEWAY_PROFILE = "instance.gateway_profile"
    INSTANCE_GATEWAY_SESSION = "instance.gateway_session"
    INSTANCE_EMAIL_CONNECTION = "instance.email_connection"
    INSTANCE_EMAIL_BINDING = "instance.email_binding"
    INSTANCE_GATEWAY_RUNTIME_FAILURE = "instance.gateway_runtime_failure"
    INSTANCE_GATEWAY_RUNTIME_READY = "instance.gateway_runtime_ready"
    INSTANCE_WEBHOOK_ENDPOINT = "instance.webhook_endpoint"
    INSTANCE_WEBHOOK_DELIVERY = "instance.webhook_delivery"
    INSTANCE_RESOURCE = "instance.resource"

    CONTEXT_METADATA = "context.metadata"
    CONTEXT_DECLARATION = "context.declaration"
    CONTEXT_SECTION = "context.section"
    CONTEXT_NAMESPACE = "context.namespace"
    CONTEXT_CHANNEL = "context.channel"
    CONTEXT_MESSAGE = "context.message"
    CONTEXT_DELIVERY = "context.delivery"
    CONTEXT_INBOX = "context.inbox"
    CONTEXT_INFERENCE = "context.inference"
    CONTEXT_CODE_RUN = "context.code_run"
    # The Operations that have not ended; every Operation is in the history.
    CONTEXT_OPERATION = "context.operation"
    CONTEXT_OPERATION_HISTORY = "context.operation_history"
    CONTEXT_WORK = "context.work"
    CONTEXT_SUBSCRIPTION = "context.subscription"
    CONTEXT_RESOURCE = "context.resource"
    CONTEXT_VALUE = "context.value"
    CONTEXT_CONFIGURATION = "context.configuration"
    CONTEXT_LEGACY_EXECUTION = "context.legacy_execution"


INSTANCE_STATE_PARTITIONS = tuple(
    sorted(
        (
            partition
            for partition in ActorStatePartition
            if partition.value.startswith("instance.")
        ),
        key=lambda partition: partition.value,
    )
)

CONTEXT_STATE_PARTITIONS = tuple(
    sorted(
        (
            partition
            for partition in ActorStatePartition
            if partition.value.startswith("context.")
        ),
        key=lambda partition: partition.value,
    )
)


def accepts_partition_catalog(
    actual: tuple[ActorStatePartition, ...],
    expected: tuple[ActorStatePartition, ...],
) -> bool:
    return actual == expected


__all__ = [
    "CONTEXT_STATE_PARTITIONS",
    "INSTANCE_STATE_PARTITIONS",
    "ActorStatePartition",
    "accepts_partition_catalog",
]
