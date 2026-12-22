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
    CONTEXT_SETTINGS = "context.settings"
    CONTEXT_PLUGIN_BINDING = "context.plugin_binding"
    CONTEXT_PLUGIN_CONFIGURATION = "context.plugin_configuration"
    CONTEXT_PLUGIN_DISABLEMENT = "context.plugin_disablement"
    CONTEXT_SECRET_BINDING = ".".join(("context", "secret_binding"))
    CONTEXT_SECRET_DISABLEMENT = ".".join(("context", "secret_disablement"))
    CONTEXT_PERMISSION_RULE = "context.permission_rule"
    CONTEXT_RESOURCE_GRANT = "context.resource_grant"
    CONTEXT_CONVERSATION_INPUT = "context.conversation_input"
    CONTEXT_RUN = "context.execution"
    CONTEXT_RUN_CONFIGURATION = "context.run_configuration"
    CONTEXT_RUN_CONFIGURATION_PART = "context.run_configuration_part"
    CONTEXT_STEP = "context.step"
    CONTEXT_CURRENT_STEP = "context.current_step"
    CONTEXT_NAMESPACE_HEAD = "context.namespace_head"
    CONTEXT_CONVERSATION = "context.conversation"
    CONTEXT_RUN_NAME = "context.run_name"
    CONTEXT_RUN_INBOX_FRAME = "context.run_inbox_frame"
    CONTEXT_RUN_INBOX_DELIVERY = "context.run_inbox_delivery"
    CONTEXT_RESULT_STORE = "context.result_store"
    CONTEXT_MAINTAINED_HISTORY = "context.maintained_history"
    CONTEXT_CODE_GOAL_REVISION = "context.code_goal_revision"
    CONTEXT_CODE_RUN_PENDING = "context.code_run_pending"
    CONTEXT_CODE_RUN_ACTIVE = "context.code_run_active"
    CONTEXT_CODE_RUN_SETTLED = "context.code_run_settled"
    CONTEXT_CODE_RUN_RECORD = "context.code_run_record"
    CONTEXT_INFERENCE_NOTE = "context.inference_note"
    CONTEXT_INFERENCE_TURN = "context.inference_turn"
    CONTEXT_INFERENCE_ADMISSION = "context.inference_admission"
    CONTEXT_NAMESPACE_VIEW = "context.namespace_view"
    CONTEXT_RECLAIM_ARCHIVE = "context.reclaim_archive"
    CONTEXT_DELEGATION = "context.delegation"
    CONTEXT_WORKSPACE_GRANTS = "context.workspace_grants"
    CONTEXT_SECTIONS_HEAD = "context.sections_head"
    CONTEXT_SECTION_ENTRY = "context.section_entry"
    CONTEXT_WORK_ITEM = "context.work_item"
    CONTEXT_SCHEDULE = "context.schedule"
    CONTEXT_GROUNDED_WRITE_VERSION = "context.grounded_write_version"
    CONTEXT_OPERATION = "context.operation"
    CONTEXT_CURRENT_OPERATION = "context.current_operation"
    CONTEXT_HISTORY_BLOB = "context.history_blob"
    CONTEXT_EVENT_SUBSCRIPTION = "context.event_subscription"
    CONTEXT_PENDING_EVENT_FIRING = "context.pending_event_firing"
    CONTEXT_STEP_PROMPT = "context.step_prompt"
    CONTEXT_PROMPT_DEFINITION = "context.prompt_definition"
    CONTEXT_REFERENCE = "context.reference"
    CONTEXT_RESOURCE = "context.resource"
    CONTEXT_RESOURCE_EXPORT = "context.resource_export"
    CONTEXT_DEFINITION_PIN = "context.definition_pin"
    CONTEXT_DELIVERY = "context.delivery"
    CONTEXT_DELIVERY_CIRCUIT = "context.delivery_circuit"
    CONTEXT_COMMUNICATION_ENDPOINT = "context.communication_endpoint"
    CONTEXT_COMMUNICATION_CHANNEL = "context.communication_channel"
    CONTEXT_COMMUNICATION_MEMBERSHIP = "context.communication_membership"
    CONTEXT_COMMUNICATION_MESSAGE = "context.communication_message"
    CONTEXT_COMMUNICATION_READ_CURSOR = "context.communication_read_cursor"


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
    if expected != CONTEXT_STATE_PARTITIONS:
        return actual == expected
    # Older stores omit these descriptors until the first write to the partition.
    optional = {
        ActorStatePartition.CONTEXT_RESULT_STORE,
        ActorStatePartition.CONTEXT_MAINTAINED_HISTORY,
        ActorStatePartition.CONTEXT_CODE_GOAL_REVISION,
        ActorStatePartition.CONTEXT_CODE_RUN_PENDING,
        ActorStatePartition.CONTEXT_CODE_RUN_ACTIVE,
        ActorStatePartition.CONTEXT_CODE_RUN_SETTLED,
        ActorStatePartition.CONTEXT_CODE_RUN_RECORD,
        ActorStatePartition.CONTEXT_INFERENCE_NOTE,
        ActorStatePartition.CONTEXT_INFERENCE_TURN,
        ActorStatePartition.CONTEXT_INFERENCE_ADMISSION,
        ActorStatePartition.CONTEXT_NAMESPACE_VIEW,
        ActorStatePartition.CONTEXT_RECLAIM_ARCHIVE,
        ActorStatePartition.CONTEXT_DELEGATION,
        ActorStatePartition.CONTEXT_WORKSPACE_GRANTS,
        ActorStatePartition.CONTEXT_SECTIONS_HEAD,
        ActorStatePartition.CONTEXT_SECTION_ENTRY,
        ActorStatePartition.CONTEXT_RUN_CONFIGURATION_PART,
    }
    return actual == tuple(
        partition
        for partition in expected
        if partition not in optional or partition in actual
    )


__all__ = [
    "CONTEXT_STATE_PARTITIONS",
    "INSTANCE_STATE_PARTITIONS",
    "ActorStatePartition",
    "accepts_partition_catalog",
]
