"""Frozen URI credentials materialize only at the authorized MCP effect."""

import asyncio
from dataclasses import replace

import pytest
from helpers.builtin_plugins import builtin_implementations
from helpers.mcp_fixture import running_mcp_fixture
from helpers.plugin_acquisition_context import context as acquisition_context
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from mcp.server.fastmcp import FastMCP
from perdura.abi.context import ContextRevision
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.handle_work import EffectDeparture
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_http_endpoint
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import McpServerPermissionObject
from perdura.abi.plugin.runtime_settings import MCPServerConfig, McpTransport
from perdura.abi.plugin.security import OpaqueSecretRef, SecretBindingMetadata
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.plugins.builtin.mcp import driver as driver_module
from perdura.plugins.builtin.mcp.driver import MCPDriver, PreparedMCPSession
from perdura.plugins.builtin.mcp.runtime_settings import (
    resolve_prepared_mcp_runtime_server,
)
from perdura.primitive.identities import InstanceId, SecretBindingId, SecretName


def configured_context(ctx, url):
    service = ProjectedRuntimeConfigService(
        payload={
            "servers": [
                {
                    "name": "local",
                    "transport": McpTransport.STREAMABLE_HTTP.value,
                    "url": url,
                }
            ]
        },
        secret_value_reader=lambda: {},
        value_sources=(
            PluginConfigValueSource(
                field_name="servers",
                entry_key="local",
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(context_id=ctx.context_id, revision=0),
            ),
        ),
    )

    async def resolve(_name):
        return service

    return replace(ctx, runtime_config_resolver=resolve)


class ObservedLock(asyncio.Lock):
    def __init__(self):
        super().__init__()
        self.waiting = asyncio.Event()

    async def acquire(self):
        if self.locked():
            self.waiting.set()
        return await super().acquire()


@pytest.mark.asyncio
async def test_stored_server_none_during_connect_lock_wait_refuses_before_contact(
    tmp_path,
    monkeypatch,
):
    server = FastMCP("current-authority", stateless_http=True)
    requests = []
    async with running_mcp_fixture(server, requests) as url:
        async with acquisition_context(tmp_path / "native") as (original, source):
            ctx = configured_context(original, url)
            lock = ObservedLock()
            with monkeypatch.context() as construction:
                construction.setattr(asyncio, "Lock", lambda: lock)
                driver = MCPDriver(implementations=builtin_implementations("tool-mcp"))
            prepared = await driver.prepare_connect({"connect_id": "local"}, ctx)
            source.grant(*prepared.requirements)
            endpoint = next(
                item
                for item in prepared.requirements
                if isinstance(item.object, McpServerPermissionObject)
            )
            await lock.acquire()
            pending = asyncio.create_task(prepared.invoke(ctx))
            try:
                await asyncio.wait_for(
                    lock.waiting.wait(), RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                source.refuse_object(endpoint.object)
                lock.release()
                with pytest.raises(PermissionError):
                    await pending
                assert not requests
            finally:
                if lock.locked():
                    lock.release()
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                prepared.close()


@pytest.mark.asyncio
async def test_stored_server_none_while_call_is_queued_refuses_before_contact(
    tmp_path, monkeypatch
):
    server = FastMCP("queued-authority", stateless_http=True)
    started, release, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
    contacts = []

    @server.tool()
    async def hold() -> str:
        contacts.append("hold")
        started.set()
        await release.wait()
        return "released"

    @server.tool()
    async def blocked() -> str:
        contacts.append("blocked")
        return "must not contact"

    departed: list[str] = []

    def departure(tool: str) -> EffectDeparture:
        async def depart() -> None:
            departed.append(tool)

        return depart

    enqueue = driver_module.enqueue_with_policy

    async def observed_enqueue(queue, item, **kwargs):
        await enqueue(queue, item, **kwargs)
        if item.call is not None and item.call.tool_name == "blocked":
            queued.set()

    monkeypatch.setattr(driver_module, "enqueue_with_policy", observed_enqueue)
    async with running_mcp_fixture(server) as url:
        async with acquisition_context(tmp_path / "native") as (original, source):
            ctx = configured_context(original, url)
            driver = MCPDriver(implementations=builtin_implementations("tool-mcp"))
            connect = await driver.prepare_connect({"connect_id": "local"}, ctx)
            source.grant(*connect.requirements)
            result = await connect.invoke(ctx)
            assert isinstance(result, dict)
            assert isinstance(result["session_id"], str)
            prepared = await driver.prepare_list(
                {"server_name": "local", "session_id": result["session_id"]}, ctx
            )
            intent = prepared.provider_input
            assert isinstance(intent, PreparedMCPSession)
            resource = await driver.open(
                {"connect_id": "local", "session_id": result["session_id"]}, ctx
            )
            call = await driver.prepare_call(
                {
                    "server_name": "local",
                    "session_id": result["session_id"],
                    "tool": "hold",
                    "arguments": {},
                },
                ctx,
            )
            requirements = call.requirements

            async def authorize():
                await ctx.require_permissions(requirements, ownership=call.ownership)

            deadline = LocalDeadline(
                asyncio.get_running_loop().time() + RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            try:
                first = await resource.start_tool_call(
                    driver_module.MCPToolCall(
                        "hold", {}, ctx.private_root, departure("hold")
                    ),
                    deadline=deadline,
                    authorize=authorize,
                )
                await asyncio.wait_for(
                    started.wait(), RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                second = await resource.start_tool_call(
                    driver_module.MCPToolCall(
                        "blocked", {}, ctx.private_root, departure("blocked")
                    ),
                    deadline=deadline,
                    authorize=authorize,
                )
                await asyncio.wait_for(
                    queued.wait(), RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                endpoint = next(
                    item
                    for item in requirements
                    if isinstance(item.object, McpServerPermissionObject)
                )
                source.refuse_object(endpoint.object)
                release.set()
                # The connection's own follow-up request is refused too, so it
                # ends and both calls report the revocation.
                for answered in (first, second):
                    with pytest.raises(PermissionError):
                        await asyncio.wait_for(
                            answered, RUNTIME_OBSERVATION_BUDGET_SECONDS
                        )
                # The transport cancelled the session; that cancels nobody who
                # closes it.
                closing = asyncio.create_task(resource.close())
                await asyncio.wait(
                    {closing}, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                assert closing.done() and not closing.cancelled()
                # A restart reads a call that never departed as not started.
                assert (contacts, departed) == (["hold"], ["hold"])
            finally:
                release.set()
                await resource.close()
                connect.close()
                prepared.close()


def test_prepared_query_keeps_binding_identity_across_value_rotation() -> None:
    values = {"access": "first/token"}
    bindings = {
        "access": SecretBindingMetadata(
            name=SecretName("access"),
            owner=IMProfileOwner.instance(),
            binding_identity=SecretBindingId("original-lifetime"),
        )
    }
    resolver = SecretResolver(
        resolve_instance_secret=values.get, binding_metadata=bindings.get
    )
    endpoint = prepare_mcp_http_endpoint(
        "https://example.test/mcp?view=public&access=discarded&access=discarded",
        query_credentials={"access": OpaqueSecretRef(name="access")},
        userinfo=None,
        instance_id=InstanceId("mcp-instance"),
        resolver=resolver,
    )
    identity = endpoint.identity
    server = MCPServerConfig(
        name="release",
        transport=McpTransport.STREAMABLE_HTTP,
        url=endpoint.public_base_url,
    )
    values["access"] = "rotated/token"
    resolved = resolve_prepared_mcp_runtime_server(
        server,
        (),
        endpoint=endpoint,
        secret_resolver=resolver,
    )
    assert resolved.configuration.url == (
        "https://example.test:443/mcp?view=public&access=rotated%2Ftoken&access=rotated%2Ftoken"
    )
    assert endpoint.identity == identity
    assert "discarded" not in identity
    assert "rotated/token" not in identity
    assert "rotated/token" in resolved.credentials
    assert "first/token" not in resolved.credentials


def test_recreated_query_binding_refuses_old_preparation_before_value_resolution() -> (
    None
):
    values = {"access": "same-value"}
    original = SecretBindingMetadata(
        name=SecretName("access"),
        owner=IMProfileOwner.instance(),
        binding_identity=SecretBindingId("original-lifetime"),
    )
    bindings = {"access": original}
    reads = []

    def resolve(name):
        reads.append(name)
        return values.get(name)

    resolver = SecretResolver(
        resolve_instance_secret=resolve, binding_metadata=bindings.get
    )
    endpoint = prepare_mcp_http_endpoint(
        "https://example.test/mcp?access=",
        query_credentials={"access": OpaqueSecretRef(name="access")},
        userinfo=None,
        instance_id=InstanceId("mcp-instance"),
        resolver=resolver,
    )
    assert reads == []
    server = MCPServerConfig(
        name="release",
        transport=McpTransport.STREAMABLE_HTTP,
        url=endpoint.public_base_url,
    )
    bindings["access"] = original.model_copy(
        update={"binding_identity": SecretBindingId("recreated-lifetime")}
    )
    with pytest.raises(PermissionError):
        resolve_prepared_mcp_runtime_server(
            server, (), endpoint=endpoint, secret_resolver=resolver
        )
    assert reads == []
    fresh = prepare_mcp_http_endpoint(
        "https://example.test/mcp?access=",
        query_credentials={"access": OpaqueSecretRef(name="access")},
        userinfo=None,
        instance_id=InstanceId("mcp-instance"),
        resolver=resolver,
    )
    assert fresh.identity != endpoint.identity
    assert fresh.requirements != endpoint.requirements
    assert reads == []
