"""A longer-lived source owner survives removal of a completed Host Instance."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.json_narrowing import as_dict
from helpers.mcp_component_authority import bind_component_authority
from helpers.mcp_sessions import invoke_prepared_mcp
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextRevision
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.host_ports import KernelOperationRegistration
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_stdio_endpoint
from perdura.abi.plugin.ownership import (
    IMProfileOwner,
    OwnerScopeKind,
    contribution_owner_chain,
)
from perdura.abi.plugin.permission import McpServerPermissionObject
from perdura.abi.plugin.runtime_settings import MCPServerConfig
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.application_services import ApplicationServices
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.bootstrap import application_host
from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.contracts.public.context_creation import (
    ContextCreateRequest,
    ContextCreateSpec,
)
from perdura.infra.plugin.package_archive import (
    build_canonical_source_members,
    read_plugin_package_contents,
)
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)
from perdura.infra.runtime.context_external_creation import LocalExternalContextCreation
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId, PrincipalId, RequestId, RunId

pytestmark = pytest.mark.contract_family("runtime.mcp")


async def _mcp_operations(
    services: ApplicationServices,
) -> tuple[dict[str, KernelOperationRegistration], ContextId, RunId]:
    call = BoundaryCallContext(
        principal_id=PrincipalId("local:operator"),
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.PUBLIC,
        request_id=RequestId("source-lease-context"),
        trace_context=BoundaryTraceContext(),
    )
    runtime = services.context_creation
    assert isinstance(runtime, LocalExternalContextCreation)
    created = (
        await runtime.create(
            MutationCallContext(call=call, idempotency_key=IdempotencyKey("context")),
            ContextCreateRequest(
                instructions="Retain the admitted MCP source lease",
                spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
            ),
        )
    ).unwrap()
    context_id = created.context_id
    subscription = runtime.contexts.subscribe(context_id)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                state = await runtime.contexts.snapshot(context_id)
                if facts := inference_read_facts(state):
                    inference_id = facts[-1].inference_id
                    break
                await subscription.receive()
    finally:
        await subscription.aclose()
    run_id = RunId(str(inference_id))
    configuration = await runtime.configurations.plugin_configuration(
        context_id, run_id
    )
    view = runtime.configurations.runtime_for(configuration)
    drivers = view.driver_registry
    assert isinstance(drivers, RuntimeDriverRegistry)
    registrar = drivers.resolve_execution_registrar(
        "mcp.connect",
        chain=contribution_owner_chain(
            context_lineage=tuple(item.context_id for item in configuration.lineage)
        ),
    )
    assert registrar is not None
    return {item.name: item for item in registrar.ops()}, context_id, run_id


def _mcp_context(
    context_id: ContextId, run_id: RunId, *, servers: list[dict[str, object]]
):
    async def resolve_config(_name: str) -> ProjectedRuntimeConfigService:
        return ProjectedRuntimeConfigService(
            payload={"servers": servers},
            secret_value_reader=lambda: {},
            value_sources=tuple(
                PluginConfigValueSource(
                    field_name="servers",
                    entry_key=str(server["name"]),
                    owner_kind=OwnerScopeKind.CONTEXT,
                    context_origin=ContextRevision(context_id=context_id, revision=0),
                )
                for server in servers
            ),
        )

    async def package_servers() -> tuple[()]:
        return ()

    context = SimpleNamespace(
        instance_id=LOCAL_INSTANCE_ID,
        context_id=context_id,
        run_id=run_id,
        resolve_runtime_config=resolve_config,
        resolve_package_mcp_servers=package_servers,
    )
    bind_component_authority(
        context,
        targets=tuple(
            McpServerPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                owner=IMProfileOwner.context(context_id),
                name=str(server["name"]),
                endpoint_identity=prepare_mcp_stdio_endpoint(
                    MCPServerConfig.model_validate(server)
                ),
            )
            for server in servers
        ),
    )
    return context


@pytest.mark.anyio
async def test_a_second_host_can_first_connect_mcp_after_the_first_instance_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = canonical_builtin_plugin_packages()
    mcp = next(item for item in sources if str(item.manifest.name) == "tool-mcp")
    members = dict(
        read_plugin_package_contents(
            mcp.content, expected_digest=mcp.content_digest
        ).entries
    )
    # A fresh admitted digest makes the late implementation's first use
    # independent of which other MCP tests this worker has already executed.
    members["source-lease-observation.txt"] = str(tmp_path).encode()
    observed_mcp = build_canonical_source_members(tmp_path / "mcp-source", members)
    monkeypatch.setattr(
        application_host,
        "shipped_builtin_plugin_packages",
        lambda: tuple(observed_mcp if item is mcp else item for item in sources),
    )
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    first_instance = tmp_path / "first-instance"
    async with (
        scripted_inference(
            first_instance,
            monkeypatch,
            (execute_python_turn("Keep the source owner open.", "await suspend()"),),
        ),
        factory.open(
            config=None,
            store_root=first_instance,
            shutdown_deadline=10.0,
            backend_server_state=build_local_only_backend_server_state(),
        ) as first,
    ):
        operations, context_id, run_id = await _mcp_operations(first)
        assert (
            await invoke_prepared_mcp(
                operations["mcp.list_configured"],
                {},
                _mcp_context(context_id, run_id, servers=[]),
            )
            == []
        )
    shutil.rmtree(first_instance)
    second_instance = tmp_path / "second-instance"
    async with (
        scripted_inference(
            second_instance,
            monkeypatch,
            (execute_python_turn("Keep the source owner open.", "await suspend()"),),
        ),
        factory.open(
            config=None,
            store_root=second_instance,
            shutdown_deadline=10.0,
            backend_server_state=build_local_only_backend_server_state(),
        ) as second,
    ):
        operations, context_id, run_id = await _mcp_operations(second)
        context = _mcp_context(
            context_id,
            run_id,
            servers=[
                {
                    "name": "source-lease",
                    "command": sys.executable,
                    "args": [
                        "-c",
                        "from mcp.server.fastmcp import FastMCP; "
                        "FastMCP('source-lease').run(transport='stdio')",
                    ],
                    "env": {},
                }
            ],
        )
        connected = as_dict(
            await invoke_prepared_mcp(
                operations["mcp.connect"], {"connect_id": "source-lease"}, context
            ),
            description="MCP session opened after the first Host was removed",
        )
        assert connected["session_id"]
        await invoke_prepared_mcp(
            operations["mcp.close"],
            {"server_name": "source-lease", "session_id": connected["session_id"]},
            context,
        )
