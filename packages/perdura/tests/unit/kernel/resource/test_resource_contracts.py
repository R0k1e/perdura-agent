import pytest
from perdura.abi.plugin.resource import (
    MediaType,
    ResourceDigest,
)
from perdura.kernel.resource.commands import (
    RegisterResource,
    decide_register_resource,
)
from perdura.kernel.resource.messages import reduce_resource_message
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    ResourceState,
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


@pytest.mark.parametrize("scope", (ResourceScope.INSTANCE, ResourceScope.CONTEXT))
def test_registration_rebuilds_scope_local_record_and_rejects_duplicates(
    scope: ResourceScope,
) -> None:
    state = ResourceState(scope=scope)
    command = RegisterResource(
        record=_record(),
        message_id=MessageId("registered"),
        occurred_at=OccurredAt(1.0),
    )
    message = decide_register_resource(
        command,
        state,
        integrity_verified=True,
    )[0]
    registered = reduce_resource_message(state, message)

    assert registered.require(ResourceId("resource")) == _record()
    with pytest.raises(ValueError, match="already registered"):
        decide_register_resource(
            command.model_copy(update={"message_id": MessageId("duplicate")}),
            registered,
            integrity_verified=True,
        )
    with pytest.raises(ValueError, match="integrity"):
        decide_register_resource(
            command,
            state,
            integrity_verified=False,
        )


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
