import pytest
from helpers.instance_rows import InstanceDesk
from perdura.abi.plugin.resource import (
    MediaType,
    ResourceDigest,
)
from perdura.kernel.resource.commands import RegisterResource, RemoveResource
from perdura.kernel.resource.messages import INSTANCE_RESOURCE_REMOVED
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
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


def test_resource_removal_deletes_the_instance_record() -> None:
    record = _record()
    desk = InstanceDesk()
    desk.run(
        RegisterResource(
            record=record,
            message_id=MessageId("registered"),
            occurred_at=OccurredAt(0.5),
        )
    )

    (fact,) = desk.run(
        RemoveResource(
            resource_id=record.resource_id,
            message_id=MessageId("resource-removed"),
            occurred_at=OccurredAt(1.0),
        )
    )

    assert fact.meta.name == INSTANCE_RESOURCE_REMOVED
    assert desk.rows.resources.records == ()


def test_resource_removal_rejects_absent_reference() -> None:
    command = RemoveResource(
        resource_id=ResourceId("absent"),
        message_id=MessageId("resource-removed"),
        occurred_at=OccurredAt(1.0),
    )

    with pytest.raises(ValueError, match="not registered"):
        InstanceDesk().run(command)
