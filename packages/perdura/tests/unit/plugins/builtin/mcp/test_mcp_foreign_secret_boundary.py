"""A self-configured MCP endpoint cannot borrow an ancestor credential."""

import asyncio
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from helpers.builtin_plugins import builtin_implementations
from helpers.config_service import build_test_config_service
from helpers.context_plugin_services import _call, _harness
from helpers.granted_objects import granted
from helpers.mcp_sessions import invoke_prepared_mcp
from perdura.abi.context import ContextRevision
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_http_endpoint
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    ObjectPermissionRule,
    ObjectPermissionRuleDraft,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PermissionRulesDraft,
    SecretBindingPermissionObject,
)
from perdura.abi.plugin.runtime_settings import MCPServerConfig, McpTransport
from perdura.abi.plugin.security import (
    OpaqueSecretRef,
    SecretBindingMetadata,
    SecretLocalDecision,
    SecretNotBoundError,
)
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_settings_use_cases import (
    ContextSecretDecisionRequest,
    ContextSettingsUseCases,
)
from perdura.app.plugin_host.context_secrets import (
    ConfiguredContextSecretResolvers,
    SameRunSecretWrites,
)
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.app.secret_reads import with_secrets
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.dashboard.context_permissions import (
    ContextPermissionsPatchRequest,
)
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.plugins.builtin.mcp.driver import MCPDriver, MCPSessionResource
from perdura.plugins.builtin.mcp.runtime_settings import (
    resolve_prepared_mcp_runtime_server,
)
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    SecretName,
)
from pydantic import SecretStr
from returns.result import Success


async def _actual_secret_fixture(root: Path):
    _plugins, runtime, backend, _materializer = _harness(root)
    config = build_test_config_service(
        root,
        secret_backend=backend,
        instance_state=lambda: runtime.state,
        plugin_registry=_materializer.registry,
    )
    service = ContextSettingsUseCases(
        runtime,
        config,
        settings=SettingsUseCases(backend, config),
    )
    return runtime, backend, service


async def _change_secret(runtime, service, key, decision, value=None):
    parent = ContextId("parent")
    result = await service.decide_secret(
        _call(key),
        parent,
        SecretName("api"),
        ContextSecretDecisionRequest(
            expected_revision=runtime.states[parent].record.revision,
            decision=decision,
            value=None if value is None else SecretStr(value),
        ),
    )
    assert isinstance(result, Success), result


@dataclass
class CurrentLineage:
    current: ContextLineage

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        assert self.current.nodes[-1].context_id == context_id
        return self.current


async def _foreign_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deny_secret: bool,
) -> None:
    owner_runtime, backend, settings = await _actual_secret_fixture(tmp_path)
    await _change_secret(
        owner_runtime,
        settings,
        "seed-parent-secret",
        SecretLocalDecision.BIND,
        "Bearer isolated-foreign-credential",
    )
    parent = owner_runtime.states[ContextId("parent")].record
    selected = next(
        item for item in parent.declarations.secret_bindings if item.name == "api"
    )
    value_reads = []
    original_resolve = backend.resolve

    def recording_resolve(binding, revision):
        value_reads.append(binding)
        return original_resolve(binding, revision)

    monkeypatch.setattr(backend, "resolve", recording_resolve)
    state = owner_runtime.states[ContextId("leaf")]
    child = state.record
    lineage = ContextLineage(nodes=(parent, child))

    def forbidden_values():
        raise AssertionError("Public MCP metadata must not request secret values")

    service = ProjectedRuntimeConfigService(
        payload={
            "servers": [
                {
                    "name": "own-server",
                    "transport": "streamable-http",
                    "url": "https://agent-selected.example/mcp",
                    "headers": {
                        "Authorization": {"kind": "opaque_secret_ref", "name": "api"}
                    },
                }
            ]
        },
        secret_value_reader=forbidden_values,
        secret_bindings={
            "api": SecretBindingMetadata(
                name=selected.name,
                owner=IMProfileOwner.context(parent.context_id),
                binding_identity=selected.binding_identity,
            )
        },
        value_sources=(
            PluginConfigValueSource(
                field_name="servers",
                entry_key="own-server",
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(context_id=child.context_id, revision=0),
            ),
        ),
    )
    current = CurrentLineage(lineage)
    live = ContextLivePermissions(child.context_id, current)
    decisions = []
    materializations = []

    async def authorize(requirements, *, ownership=()):
        decision = await live.resolve(requirements, ownership=ownership)
        decisions.append(decision)
        if decision.denied or decision.missing:
            raise PermissionError("MCP authority refused")
        return granted(requirements)

    async def materialize_secrets(request):
        materializations.append(request)
        stored = {str(binding.name): binding for binding in request.bindings}

        def binding_metadata(name):
            return stored.get(str(name))

        def read(name):
            binding = stored[str(name)]
            declared = next(
                item
                for item in parent.declarations.secret_bindings
                if item.name == binding.name
                and item.binding_identity == binding.binding_identity
            )
            value = backend.resolve(
                SecretBindingKey(
                    owner_kind=SecretBindingOwnerKind.CONTEXT,
                    owner_id=str(binding.owner.owner_id),
                    name=str(binding.name),
                ),
                declared.revision,
            )
            if value is None:
                raise PermissionError("Admitted secret value is unavailable")
            return value

        values = await with_secrets(lambda: {name: read(name) for name in stored})
        return SecretResolver(values.get, binding_metadata=binding_metadata)

    context = SimpleNamespace(
        instance_id=InstanceId("isolated-instance"),
        context_id=child.context_id,
        run_id=None,
        require_permissions=authorize,
        resolve_runtime_config=AsyncMock(return_value=service),
        resolve_package_mcp_servers=AsyncMock(return_value=()),
        run_owned_operations=SimpleNamespace(materialize_secrets=materialize_secrets),
    )
    driver = MCPDriver(
        implementations=builtin_implementations("tool-mcp"),
    )
    operations = {item.name: item for item in driver.ops()}
    listed = await invoke_prepared_mcp(operations["mcp.list_configured"], {}, context)
    assert listed[0]["connect_id"] == "own-server"
    assert value_reads == []
    prepared = await driver.prepare_connect({"connect_id": "own-server"}, context)
    server = prepared.requirements[0].object
    assert server.owner == IMProfileOwner.context(child.context_id)
    secret = next(
        requirement.object
        for requirement in prepared.requirements
        if isinstance(requirement.object, SecretBindingPermissionObject)
    )
    assert secret.owner == IMProfileOwner.context(parent.context_id)
    rules = [
        ObjectPermissionRule(
            id="server-write",
            object=server,
            level=PermissionLevel.READ_WRITE,
            lifetime=PermissionRuleLifetime.CONTINUING,
            owner_context_id=child.context_id,
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        )
    ]
    if deny_secret:
        rules.append(
            ObjectPermissionRule(
                id="foreign-secret-none",
                object=secret,
                level=PermissionLevel.NONE,
                lifetime=PermissionRuleLifetime.CONTINUING,
                owner_context_id=child.context_id,
                provenance=PermissionRuleProvenance.OPERATOR_EDIT,
            )
        )
    current.current = ContextLineage(
        nodes=(
            parent,
            child.model_copy(
                update={
                    "declarations": ContextDeclarations(
                        permissions=PermissionConfiguration(rules=tuple(rules))
                    )
                }
            ),
        )
    )
    opened = AsyncMock()
    monkeypatch.setattr(MCPSessionResource, "open", opened)
    if deny_secret:
        with pytest.raises(PermissionError):
            await invoke_prepared_mcp(
                operations["mcp.connect"], {"connect_id": "own-server"}, context
            )
        assert decisions[-1].denied
        assert value_reads == []
        opened.assert_not_awaited()
        return
    connected = await invoke_prepared_mcp(
        operations["mcp.connect"], {"connect_id": "own-server"}, context
    )
    assert isinstance(connected, dict)
    assert isinstance(connected["session_id"], str)
    assert materializations
    assert any(
        binding.name == "api"
        for request in materializations
        for binding in request.bindings
    )
    assert value_reads
    assert all(item.name == "api" for item in value_reads)
    opened.assert_awaited()
    assert not decisions[-1].denied
    assert not decisions[-1].missing


@pytest.mark.asyncio
@pytest.mark.parametrize("deny_secret", [False, True])
async def test_parent_secret_materializes_for_own_server_unless_a_rule_forbids_it(
    tmp_path, monkeypatch, deny_secret
):
    await _foreign_boundary(tmp_path, monkeypatch, deny_secret)


def _current_context_resolver(runtime, backend):
    configuration = resolve_context(
        ContextLineage(
            nodes=(
                runtime.states[ContextId("parent")].record,
                runtime.states[ContextId("leaf")].record,
            )
        )
    )
    return ConfiguredContextSecretResolvers(
        configuration, backend, SameRunSecretWrites(runtime.now_at_once, backend)
    )(context_id=ContextId("leaf"), run_id=None)


async def _actual_lifetime(root: Path):
    runtime, backend, settings = await _actual_secret_fixture(root)
    await _change_secret(
        runtime,
        settings,
        "create-binding",
        SecretLocalDecision.BIND,
        "first-lifetime-value",
    )
    original = next(
        item
        for item in runtime.states[
            ContextId("parent")
        ].record.declarations.secret_bindings
        if item.name == "api"
    )
    resolver = _current_context_resolver(runtime, backend)

    def endpoint(current):
        return prepare_mcp_http_endpoint(
            "https://example.test/mcp?access=",
            query_credentials={"access": OpaqueSecretRef(name="api")},
            userinfo=None,
            instance_id=InstanceId("isolated-instance"),
            resolver=current,
        )

    prepared = endpoint(resolver)
    leaf = ContextId("leaf")
    approved = await settings.patch_permissions(
        _call("approve-original-binding"),
        leaf,
        ContextPermissionsPatchRequest(
            expected_revision=runtime.states[leaf].record.revision,
            permissions=PermissionRulesDraft(
                rules=(
                    ObjectPermissionRuleDraft(
                        object=prepared.requirements[0].object,
                        level=PermissionLevel.READ,
                        lifetime=PermissionRuleLifetime.CONTINUING,
                    ),
                )
            ),
        ),
    )
    assert isinstance(approved, Success), approved
    policy = CurrentLineage(
        ContextLineage(
            nodes=(
                runtime.states[ContextId("parent")].record,
                runtime.states[leaf].record,
            )
        )
    )
    live = ContextLivePermissions(leaf, policy)
    decision = await live.resolve(prepared.requirements)
    assert not decision.missing and not decision.denied
    server = MCPServerConfig(
        name="source",
        transport=McpTransport.STREAMABLE_HTTP,
        url=prepared.public_base_url,
    )
    await _change_secret(
        runtime,
        settings,
        "rotate-binding",
        SecretLocalDecision.BIND,
        "rotated-lifetime-value",
    )
    rotated = next(
        item
        for item in runtime.states[
            ContextId("parent")
        ].record.declarations.secret_bindings
        if item.name == "api"
    )
    assert rotated.binding_identity == original.binding_identity
    assert rotated.revision != original.revision
    assert (
        resolver.binding_metadata("api").binding_identity == original.binding_identity
    )
    materialized = await with_secrets(
        partial(
            resolve_prepared_mcp_runtime_server,
            server,
            (),
            endpoint=prepared,
            secret_resolver=_current_context_resolver(runtime, backend),
        )
    )
    assert "rotated-lifetime-value" in materialized.credentials
    frozen_materialized = await with_secrets(
        partial(
            resolve_prepared_mcp_runtime_server,
            server,
            (),
            endpoint=prepared,
            secret_resolver=resolver,
        )
    )
    assert "rotated-lifetime-value" in frozen_materialized.credentials

    await _change_secret(
        runtime, settings, "delete-binding", SecretLocalDecision.INHERIT
    )
    await _change_secret(
        runtime,
        settings,
        "recreate-binding",
        SecretLocalDecision.BIND,
        "rotated-lifetime-value",
    )
    recreated = next(
        item
        for item in runtime.states[
            ContextId("parent")
        ].record.declarations.secret_bindings
        if item.name == "api"
    )
    assert recreated.binding_identity != original.binding_identity
    reads = []
    resolve = backend.resolve

    def tracked(binding, revision):
        reads.append(binding)
        return resolve(binding, revision)

    backend.resolve = tracked
    current = _current_context_resolver(runtime, backend)
    with pytest.raises(PermissionError):
        resolve_prepared_mcp_runtime_server(
            server, (), endpoint=prepared, secret_resolver=current
        )
    with pytest.raises((PermissionError, SecretNotBoundError)):
        resolve_prepared_mcp_runtime_server(
            server, (), endpoint=prepared, secret_resolver=resolver
        )
    assert reads == []
    fresh = endpoint(current)
    assert fresh.identity != prepared.identity
    assert fresh.requirements != prepared.requirements
    policy.current = ContextLineage(
        nodes=(runtime.states[ContextId("parent")].record, runtime.states[leaf].record)
    )
    decision = await live.resolve(fresh.requirements)
    assert not decision.missing
    assert not decision.denied

    assert reads == []


@pytest.mark.asyncio
async def test_actual_context_binding_rotation_and_recreation_requalify_prepared_uri(
    tmp_path,
):
    await _actual_lifetime(tmp_path)


async def _diagnostic():
    with TemporaryDirectory(prefix="mcp-binding-lifetime-") as root:
        await _actual_lifetime(Path(root))
    for denied in (False, True):
        with TemporaryDirectory(prefix="mcp-foreign-binding-") as root:
            with pytest.MonkeyPatch.context() as patch:
                await _foreign_boundary(Path(root), patch, denied)
    print(
        "actual Context binding lifetime and foreign-permission MCP scenarios passed; no Host runtime or install started"
    )


if __name__ == "__main__":
    asyncio.run(_diagnostic())
