import pytest
from helpers.instance_rows import InstanceDesk
from perdura.abi.plugin.resource import (
    MediaType,
    ResourceDigest,
)
from perdura.kernel.resource.commands import RegisterResource
from perdura.kernel.resource.messages import INSTANCE_RESOURCE_REGISTERED
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceStoreLocator,
)
from perdura.primitive.identities import MessageId, OccurredAt, ResourceId
from pydantic import ValidationError


def _record(resource_id: str = "resource") -> ResourceRecord:
    digest = ResourceDigest("a" * 64)
    return ResourceRecord(
        resource_id=ResourceId(resource_id),
        digest=digest,
        size=ByteCount(3),
        media_type=MediaType("text/plain"),
        locator=ResourceStoreLocator(f"sha256/aa/{digest}"),
    )


def test_registration_keeps_one_instance_record_and_rejects_duplicates() -> None:
    command = RegisterResource(
        record=_record(),
        message_id=MessageId("registered"),
        occurred_at=OccurredAt(1.0),
    )
    desk = InstanceDesk()
    (fact,) = desk.run(command)

    assert fact.meta.name == INSTANCE_RESOURCE_REGISTERED
    assert desk.rows.resources.require(ResourceId("resource")) == _record()
    with pytest.raises(ValueError, match="already registered"):
        desk.run(command.model_copy(update={"message_id": MessageId("duplicate")}))
    unverified = InstanceDesk(verify_resource=lambda _record: False)
    with pytest.raises(ValueError, match="integrity"):
        unverified.run(command)
    assert unverified.rows.resources.records == ()


def test_locator_is_relative_confined_and_canonical_for_digest() -> None:
    for locator in ("/tmp/file", "../escape", "sha256/aa/../escape", "C:\\host"):
        with pytest.raises(ValidationError):
            ResourceRecord(
                resource_id=ResourceId("resource"),
                digest=ResourceDigest("a" * 64),
                size=ByteCount(1),
                media_type=MediaType("text/plain"),
                locator=ResourceStoreLocator(locator),
            )
    with pytest.raises(ValidationError, match="canonical"):
        ResourceRecord(
            resource_id=ResourceId("resource"),
            digest=ResourceDigest("a" * 64),
            size=ByteCount(1),
            media_type=MediaType("text/plain"),
            locator=ResourceStoreLocator("sha256/bb/" + "a" * 64),
        )
