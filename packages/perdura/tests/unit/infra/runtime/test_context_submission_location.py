"""Published resource locations retain the actually authorized native source."""

import pytest
from helpers.native_creation_scenario import native_creation_scenario
from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.resource_attachment import ResourceLocationRoot


async def test_published_location_opens_the_same_source_that_supplied_the_bytes(
    tmp_path,
):
    async with native_creation_scenario(tmp_path) as scenario:
        projection = await scenario.projection()
        source = projection.workdir / "reports" / "result.csv"
        source.parent.mkdir()
        source.write_bytes(b"symbol,usd\nBTC,59900\n")
        requested = scenario.requested()
        caller = await scenario.record(
            ContextHostOperation.CREATE.value, requested.model_dump(mode="json")
        )
        async with scenario.coordinator.hold():
            prepared = await scenario.publication_source.read_publication_held(
                caller, str(source)
            )
            submitted = await scenario.files.read_held(caller, str(source))
        assert prepared.canonical_path == str(source.resolve())
        assert prepared.location is not None
        assert prepared.location.root is ResourceLocationRoot.WORKSPACE
        assert prepared.location.context_id == scenario.context_id
        assert (
            projection.workdir / prepared.location.path
        ).read_bytes() == prepared.content
        assert submitted.location == prepared.location
        assert submitted.content == prepared.content == source.read_bytes()


pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]
