"""Host composition records named startup phases on the live diagnostics document."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.config_service import build_test_bootstrap_config
from helpers.instance_cache import plugin_package_root_store_for_tests
from perdura.abi.observability import RuntimeStartupPhaseName
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.bootstrap.http_server import bind_listen_sockets, open_host_server_state
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)
from perdura.primitive.identities import RequestId
from returns.result import Success

_CLI_PHASES = (
    RuntimeStartupPhaseName.CONFIG_LOAD,
    RuntimeStartupPhaseName.PLUGIN_DECLARATION,
    RuntimeStartupPhaseName.BROWSER_PROBE,
    RuntimeStartupPhaseName.PROCESS_BOUNDARY,
    RuntimeStartupPhaseName.STORE_OPEN,
    RuntimeStartupPhaseName.STORE_RECOVER,
    RuntimeStartupPhaseName.PROVIDER_INIT,
)


def _operator_call() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId("startup-diagnostics"),
        principal_id="local:operator",
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.LOCAL_CLI,
        trace_context=BoundaryTraceContext(),
    )


def _assert_recorded_phases(
    phases: tuple[object, ...],
    expected: tuple[RuntimeStartupPhaseName, ...],
) -> None:
    names = tuple(phase.name for phase in phases)
    assert set(names) == set(expected)
    for phase in phases:
        assert phase.duration_ns == phase.end_ns - phase.start_ns
        assert phase.duration_ns >= 0
        assert phase.start_ns <= phase.end_ns


@pytest.mark.anyio
async def test_factory_open_projects_cli_startup_phases(
    tmp_path: Path,
    diagnostic_runtime_cache: Path,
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
        result = await services.diagnostics.system(_operator_call())
        assert isinstance(result, Success)
        assert result.unwrap().root.storage.shared_task_environment_bytes.bytes > 0
        startup = result.unwrap().root.startup
        _assert_recorded_phases(startup.phases, _CLI_PHASES)
        assert RuntimeStartupPhaseName.HTTP_READY not in {
            phase.name for phase in startup.phases
        }
        if startup.phases:
            assert startup.duration_ns == (
                max(phase.end_ns for phase in startup.phases)
                - min(phase.start_ns for phase in startup.phases)
            )


@pytest.mark.anyio
async def test_http_host_projects_http_ready(
    tmp_path: Path,
    diagnostic_runtime_cache: Path,
) -> None:
    paths = build_instance_paths(repo_root=Path.cwd(), instance_dir=tmp_path)
    (listener,) = bind_listen_sockets(("127.0.0.1",), port=0)
    try:
        port = listener.getsockname()[1]
        async with open_host_server_state(
            paths=paths,
            shutdown_deadline=10.0,
            dashboard_port=port,
            plugin_package_roots=plugin_package_root_store_for_tests(),
        ) as state:
            result = await state.services.diagnostics.system(_operator_call())
            assert isinstance(result, Success)
            startup = result.unwrap().root.startup
            expected = (*_CLI_PHASES, RuntimeStartupPhaseName.HTTP_READY)
            _assert_recorded_phases(startup.phases, expected)
    finally:
        listener.close()


pytestmark = pytest.mark.contract_family("runtime.host")
