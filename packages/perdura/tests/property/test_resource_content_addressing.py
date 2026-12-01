from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from perdura.abi.plugin.resource import MediaType
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import ResourceId


@given(data=st.binary(max_size=4096))
@settings(suppress_health_check=(HealthCheck.function_scoped_fixture,))
def test_arbitrary_bytes_round_trip_by_verified_digest(
    data: bytes, tmp_path: Path
) -> None:
    store = ContentAddressedResourceStore(tmp_path / "resources")
    written = store.put(data)
    record = ResourceRecord(
        resource_id=ResourceId("resource"),
        digest=written.digest,
        size=written.size,
        media_type=MediaType("application/octet-stream"),
        locator=written.locator,
    )

    assert store.read(record) == data
