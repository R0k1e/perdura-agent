"""Context Plugin entry removal over the HTTP and runtime boundaries."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request
from helpers.config_service import build_test_config_service
from helpers.context_execution import read_responsible
from helpers.context_plugin_services import _Agent
from helpers.external_context_bootstrap import bootstrap_harness
from httpx import ASGITransport, AsyncClient
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.plugin.configuration import PluginConfigEntryRemoval
from perdura.abi.plugin.runtime_settings import MCPSettingsView
from perdura.api.http.dashboard.context_plugins import router
from perdura.api.http.deps import get_application_services
from perdura.app.context_plugin_use_cases import ContextPluginUseCases
from perdura.app.plugin_host.runtime_config_binding import (
    effective_context_plugin_configuration,
)
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.dashboard.context_plugins import (
    ContextPluginConfigPatchRequest,
)
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    OperationId,
    PluginName,
    RunId,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_PLUGIN = PluginName("tool-mcp")


def _server(name: str, command: str) -> dict[str, object]:
    return {"name": name, "command": command, "args": [], "transport": "stdio"}


def _server_names(view: dict[str, object]) -> tuple[str, ...]:
    values = view["values"]
    assert isinstance(values, dict)
    servers = values["servers"]
    assert isinstance(servers, list)
    return tuple(str(server["name"]) for server in servers)


def _removed_entries(view: dict[str, object], field_name: str) -> tuple[str, ...]:
    removals = view["removals"]
    assert isinstance(removals, list)
    return tuple(
        str(removal["entry_key"])
        for removal in removals
        if removal["field_name"] == field_name
    )


def _identity_keys(view: dict[str, object]) -> dict[str, str]:
    units = view["inheritance_units"]
    assert isinstance(units, list)
    return {str(unit["field_name"]): str(unit["identity_key"]) for unit in units}


def _sources(view: dict[str, object]) -> tuple[tuple[str, str | None, str, str], ...]:
    sources = view["inherited_sources"]
    assert isinstance(sources, list)
    return tuple(
        (
            str(source["field_name"]),
            None if source["entry_key"] is None else str(source["entry_key"]),
            str(source["owner_kind"]),
            str(source["context_origin"]["context_id"]),
        )
        for source in sources
    )


def _local_server_names(view: dict[str, object]) -> tuple[str, ...]:
    local_values = view["local_values"]
    assert isinstance(local_values, dict)
    servers = local_values.get("servers", [])
    assert isinstance(servers, list)
    return tuple(str(server["name"]) for server in servers)


def _entry_origin_is_total(view: dict[str, object], *, field_name: str) -> bool:
    """Every projected entry is local or has exactly one inherited source."""

    identity_key = _identity_keys(view)[field_name]
    values = view["values"]
    assert isinstance(values, dict)
    entries = values[field_name]
    assert isinstance(entries, list)
    local_values = view["local_values"]
    assert isinstance(local_values, dict)
    local_entries = local_values.get(field_name, [])
    assert isinstance(local_entries, list)
    local_keys = frozenset(str(entry[identity_key]) for entry in local_entries)
    sourced = tuple(
        entry_key
        for source_field, entry_key, _, _ in _sources(view)
        if source_field == field_name and entry_key is not None
    )
    if frozenset(sourced) & local_keys:
        return False
    return all(
        (str(entry[identity_key]) in local_keys)
        ^ (sourced.count(str(entry[identity_key])) == 1)
        for entry in entries
    )


def _http_app(tmp_path: Path, *, inherited_servers: tuple[dict[str, object], ...]):
    bootstrap, runtime, backend, registry = bootstrap_harness(
        tmp_path, inherited_servers=inherited_servers
    )

    class Services:
        context_plugins = bootstrap.context_plugins

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_application_services] = lambda: Services()

    @app.middleware("http")
    async def authenticated_operator(request: Request, call_next):
        request.state.principal_id = "operator"
        return await call_next(request)

    return app, runtime, registry, bootstrap.context_plugins


def _context_config_path(context_id: str = "leaf") -> str:
    return f"/ui-api/v1/contexts/{context_id}/plugins/{_PLUGIN}/config"


async def _patch_context_config(
    client: AsyncClient,
    *,
    expected_revision: int,
    values: dict[str, object],
    removals: list[dict[str, str]] | None = None,
    idempotency_key: str = "context-plugin-config",
) -> httpx.Response:
    return await client.patch(
        _context_config_path(),
        headers={
            "Idempotency-Key": idempotency_key,
            "X-Request-ID": idempotency_key,
        },
        json={
            "expected_revision": expected_revision,
            "values": values,
            "removals": [] if removals is None else removals,
        },
    )


@pytest.mark.anyio
async def test_context_removes_one_inherited_entry_and_keeps_runtime_projection_in_sync(
    tmp_path: Path,
) -> None:
    app, runtime, registry, _ = _http_app(
        tmp_path,
        inherited_servers=(_server("main", "main"), _server("backup", "backup")),
    )
    async with AsyncClient(
        base_url="http://perdura.test",
        transport=ASGITransport(app=app),
        headers={"X-Request-ID": "read-context-plugin"},
    ) as client:
        initial_response = await client.get(_context_config_path())
        assert initial_response.status_code == 200, initial_response.text
        initial = initial_response.json()["config"]
        assert frozenset(_server_names(initial)) == {"main", "backup"}
        assert _identity_keys(initial) == {
            "servers": "name",
            "credentials": "connect_id",
        }

        local_write = await _patch_context_config(
            client,
            expected_revision=0,
            values={"servers": [_server("local", "local")]},
            idempotency_key="context-adds-local-server",
        )
        assert local_write.status_code == 200, local_write.text
        local_view = local_write.json()["config"]
        assert _local_server_names(local_view) == ("local",)
        assert frozenset(_sources(local_view)) == frozenset(
            (
                ("servers", "main", "context", "parent"),
                ("servers", "backup", "context", "parent"),
            )
        )
        assert frozenset(_server_names(local_view)) == {"local", "main", "backup"}
        assert _entry_origin_is_total(local_view, field_name="servers")

        removal = await _patch_context_config(
            client,
            expected_revision=1,
            values={"servers": []},
            removals=[{"field_name": "servers", "entry_key": "main"}],
            idempotency_key="context-removes-main",
        )
        assert removal.status_code == 200, removal.text
        removed_view = removal.json()["config"]
        assert _server_names(removed_view) == ("backup",)
        assert _removed_entries(removed_view, "servers") == ("main",)
        assert _sources(removed_view) == (("servers", "backup", "context", "parent"),)

        parent_response = await client.get(_context_config_path("parent"))
        assert parent_response.status_code == 200, parent_response.text
        assert frozenset(_server_names(parent_response.json()["config"])) == {
            "main",
            "backup",
        }

    leaf_state = runtime.states[ContextId("leaf")]
    stored = leaf_state.record.declarations.plugin_configurations
    assert len(stored) == 1
    assert [
        (item.field_name, item.entry_key) for item in stored[0].config.removals
    ] == [("servers", "main")]

    configuration = await runtime.configuration_for(leaf_state)
    effective = effective_context_plugin_configuration(
        configuration,
        _PLUGIN,
        inheritance_units=registry.plugin_config_inheritance_units(_PLUGIN),
    )
    assert effective.config is not None
    runtime_names = tuple(
        server.name
        for server in MCPSettingsView.model_validate(effective.config.values).servers
    )
    assert frozenset(runtime_names) == frozenset(_server_names(removed_view))


@pytest.mark.anyio
async def test_empty_context_declaration_does_not_record_an_entry_removal(
    tmp_path: Path,
) -> None:
    app, runtime, _, _ = _http_app(
        tmp_path, inherited_servers=(_server("backup", "backup"),)
    )
    async with AsyncClient(
        base_url="http://perdura.test",
        transport=ASGITransport(app=app),
        headers={"X-Request-ID": "read-context-plugin"},
    ) as client:
        written = await _patch_context_config(
            client,
            expected_revision=0,
            values={"servers": []},
            idempotency_key="context-inherits-backup",
        )
        assert written.status_code == 200, written.text
        view = written.json()["config"]
        assert _server_names(view) == ("backup",)
        assert _removed_entries(view, "servers") == ()

    local = runtime.states[ContextId("leaf")].record.declarations.plugin_configurations
    assert len(local) == 1
    assert local[0].config.removals == ()


@pytest.mark.anyio
async def test_context_owner_cannot_declare_and_remove_the_same_entry(
    tmp_path: Path,
) -> None:
    app, runtime, _, _ = _http_app(
        tmp_path, inherited_servers=(_server("main", "main"),)
    )
    async with AsyncClient(
        base_url="http://perdura.test",
        transport=ASGITransport(app=app),
        headers={"X-Request-ID": "write-invalid-context-plugin"},
    ) as client:
        refused = await _patch_context_config(
            client,
            expected_revision=0,
            values={"servers": [_server("main", "local")]},
            removals=[{"field_name": "servers", "entry_key": "main"}],
            idempotency_key="context-contradicts-itself",
        )
        assert refused.status_code >= 400, refused.text

    assert runtime.states[ContextId("leaf")].record.revision == 0
    assert (
        runtime.states[ContextId("leaf")].record.declarations.plugin_configurations
        == ()
    )


@pytest.mark.anyio
async def test_context_agent_configuration_records_the_same_inherited_entry_removal(
    tmp_path: Path,
) -> None:
    bootstrap, runtime, backend, registry = bootstrap_harness(
        tmp_path,
        inherited_servers=(_server("main", "main"), _server("backup", "backup")),
    )
    parent = runtime.states[ContextId("parent")]
    leaf = runtime.states[ContextId("leaf")]
    lineage = ContextLineage(nodes=(parent.record, leaf.record))
    runtime.states[ContextId("leaf")] = admit_run(
        leaf,
        RunInvocation(
            context_id=ContextId("leaf"),
            run_id=RunId("agent"),
            operation_id=OperationId("agent-admission"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(leaf),
        system_recovery_ceiling=3,
    )
    config = build_test_config_service(
        tmp_path,
        secret_backend=backend,
        instance_state=lambda: runtime.state,
        plugin_registry=registry,
    )
    service = ContextPluginUseCases(
        runtime,
        configurations=runtime.queries,
        plugins=bootstrap.plugins,
        settings=SettingsUseCases(backend, config),
        config=config,
        secret_backend=backend,
        agent_access=_Agent(runtime),
    )

    caller = ContextCaller(
        context_id=ContextId("leaf"),
        run_id=RunId("agent"),
        operation_id=OperationId("configure"),
    )
    configured = await service.configure_agent(
        caller,
        ContextId("leaf"),
        _PLUGIN,
        ContextPluginConfigPatchRequest(
            expected_revision=0,
            values={"servers": []},
            removals=(
                PluginConfigEntryRemoval(field_name="servers", entry_key="main"),
            ),
        ),
        idempotency_key=IdempotencyKey("agent-removes-main"),
    )

    assert _server_names(configured.config.model_dump(mode="json")) == ("backup",)
    stored = runtime.states[ContextId("leaf")].record.declarations.plugin_configurations
    assert len(stored) == 1
    assert [
        (item.field_name, item.entry_key) for item in stored[0].config.removals
    ] == [("servers", "main")]
