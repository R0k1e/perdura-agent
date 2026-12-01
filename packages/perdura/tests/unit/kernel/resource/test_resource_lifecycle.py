import pytest
from perdura.abi.plugin.resource import (
    MediaType,
    ResourceDigest,
)
from perdura.kernel.resource.commands import (
    RemoveResource,
    decide_remove_resource,
)
from perdura.kernel.resource.messages import reduce_resource_message
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    ResourceState,
    canonical_resource_locator,
)
from perdura.primitive.identities import MessageId, OccurredAt, ResourceId


def _record() -> ResourceRecord:
    digest = ResourceDigest("a" * 64)
    return ResourceRecord(
        resource_id=ResourceId("plugin-package"),
        digest=digest,
        size=ByteCount(4),
        media_type=MediaType("application/zip"),
        locator=canonical_resource_locator(digest),
    )


def test_resource_removal_deletes_only_the_owning_scope_reference() -> None:
    record = _record()
    state = ResourceState(scope=ResourceScope.INSTANCE, records=(record,))
    command = RemoveResource(
        resource_id=record.resource_id,
        message_id=MessageId("resource-removed"),
        occurred_at=OccurredAt(1.0),
    )

    message = decide_remove_resource(command, state)[0]
    removed = reduce_resource_message(state, message)

    assert removed.records == ()


def test_resource_removal_rejects_absent_reference() -> None:
    command = RemoveResource(
        resource_id=ResourceId("absent"),
        message_id=MessageId("resource-removed"),
        occurred_at=OccurredAt(1.0),
    )

    with pytest.raises(ValueError, match="not registered"):
        decide_remove_resource(
            command,
            ResourceState(scope=ResourceScope.INSTANCE),
        )
