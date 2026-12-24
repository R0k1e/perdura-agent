"""Starting the runtime leaves durable proof of the configuration it ran under."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.config_service import (
    build_test_bootstrap_config,
)
from helpers.instance_cache import plugin_package_root_store_for_tests
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.message_history import (
    MAX_HISTORY_PAGE_SIZE,
    MessageHistoryApplicationService,
)
from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)
from perdura.kernel.instance.run_manifest import (
    RUN_MANIFEST_RECORDED_NAME,
)
from perdura.primitive.identities import LogPosition, PrincipalId, RequestId
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.host")

_MANIFEST_NAME = str(RUN_MANIFEST_RECORDED_NAME)


async def _recorded_manifests(
    history: MessageHistoryApplicationService,
) -> tuple[dict[str, object], ...]:
    result = await history.instance(
        BoundaryCallContext(
            request_id=RequestId("run-manifest-history"),
            principal_id=PrincipalId("local:operator"),
            capabilities=frozenset(),
            source_plane=BoundarySourcePlane.DASHBOARD,
            trace_context=BoundaryTraceContext(),
        ),
        after=LogPosition(0),
        limit=MAX_HISTORY_PAGE_SIZE,
    )
    assert isinstance(result, Success), result
    page = result.unwrap()
    assert page.next_after_position is None
    return tuple(
        dict(record.data)
        for record in page.records
        if record.message_name == _MANIFEST_NAME
        if isinstance(record.data, dict)
    )


@pytest.mark.anyio
async def test_a_started_runtime_records_the_bounds_it_resolved(
    tmp_path: Path,
) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )

    async with factory.open(
        config=build_test_bootstrap_config(),
        store_root=tmp_path,
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ) as services:
        recorded = await _recorded_manifests(services.history)

    (manifest,) = recorded
    assert isinstance(manifest["observation_window"], int)
    assert isinstance(manifest["observation_window_ceiling"], int)
    assert manifest["observation_window_ceiling"] >= manifest["observation_window"]
    assert "context_window" in manifest


@pytest.mark.anyio
async def test_each_run_of_one_instance_records_its_own_manifest(
    tmp_path: Path,
) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )

    for _ in range(2):
        async with factory.open(
            config=build_test_bootstrap_config(),
            store_root=tmp_path,
            shutdown_deadline=1.0,
            backend_server_state=build_local_only_backend_server_state(),
        ) as services:
            recorded = await _recorded_manifests(services.history)

    assert len(recorded) == 2
