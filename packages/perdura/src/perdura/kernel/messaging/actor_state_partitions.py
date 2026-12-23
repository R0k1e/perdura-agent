"""Closed physical partition catalogs for materialized Actor current state."""

from enum import StrEnum, unique


@unique
class ActorStatePartition(StrEnum):
    INSTANCE_DIRECTORY = "instance.directory"
    INSTANCE_SETTINGS = "instance.settings"
    INSTANCE_PLUGIN = "instance.plugin"
    INSTANCE_CONNECTION = "instance.connection"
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
