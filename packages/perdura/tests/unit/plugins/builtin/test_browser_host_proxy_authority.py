"""The real browser proxy authorizes and routes the Host endpoint it names."""

import asyncio
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import pytest
from helpers.held_contexts import HeldContext, HeldContexts
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.infra.runtime.context_live_permissions import ContextOwnedPermissions
from perdura.infra.runtime.execution.context_network_admission import (
    CallNetworkAdmission,
    ContextNetworkAdmission,
)
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.resolution import ContextLineage
from perdura.plugins.builtin.browser.driver import BrowserNetworkProxy
from perdura.primitive.identities import ContextId, InstanceId, MessageId, OperationId

INSTANCE = InstanceId("browser-host-proxy")
OWNER = ContextId("browser-owner")


class Authority:
    def __init__(self):
        self.rules = ()
        self.network = True
        self.approval = ApprovalPolicy.ON_REQUEST
        self.live = ContextLivePermissions(OWNER, self)
        self.seen = []

    async def lineage(self, context_id):
        return ContextLineage(
            network=self.network,
            approval=self.approval,
            nodes=(
                ContextRecord(
                    context_id=OWNER,
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    title="Browser proxy",
                    instructions="",
                    declarations=ContextDeclarations(
                        permissions=PermissionConfiguration(rules=self.rules)
                    ),
                ),
            ),
        )

    async def require_permissions(self, requirements, *, reason, ownership=()):
        self.seen.append((requirements, ownership))
        decision = await self.live.resolve(requirements, ownership=ownership)
        if decision.denied:
            raise PermissionDeniedError(decision.denied)
        if decision.missing:
            raise PermissionRequiredError(
                requirements=decision.missing,
                request_message_ids=(MessageId("approval"),),
            )

    def rule(self, *, namespace, port, level):
        self.rules = (
            *self.rules,
            ObjectPermissionRule(
                id=f"rule-{len(self.rules)}",
                object=NetworkEndpointPermissionObject(
                    instance_id=INSTANCE,
                    namespace=namespace,
                    host="127.0.0.1",
                    port=port,
                ),
                level=level,
                lifetime=PermissionRuleLifetime.CONTINUING,
                owner_context_id=OWNER,
                provenance=PermissionRuleProvenance.OPERATOR_EDIT,
            ),
        )


@asynccontextmanager
async def origin():
    requests = []

    async def accept(reader, writer):
        try:
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\nhost"
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1], requests
    finally:
        server.close()
        await server.wait_closed()


async def request(proxy, port, scheme):
    address = urlsplit(proxy.url)
    reader, writer = await asyncio.open_connection(address.hostname, address.port)
    try:
        if scheme == "https":
            writer.write(
                f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode()
            )
            await writer.drain()
            header = await reader.readuntil(b"\r\n\r\n")
            assert header.startswith(b"HTTP/1.1 200")
            target = "/"
        else:
            target = f"http://127.0.0.1:{port}/"
        writer.write(f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
        await writer.drain()
        return await reader.read()
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.anyio
@pytest.mark.parametrize("scheme", ["http", "https"])
async def test_network_on_routes_host_and_network_off_stops_the_next_hop(
    scheme,
):
    authority = Authority()
    # Deliberately isolated: a Task loopback route cannot reach this Host origin.
    proxy = BrowserNetworkProxy(
        TaskEgressAuthority(admission=authority, instance_id=INSTANCE),
        browser_id="host-proxy",
    )
    async with origin() as (port, requests):
        authority.rule(
            namespace=NetworkNamespace.HOST,
            port=port,
            level=PermissionLevel.READ_WRITE,
        )
        await proxy.open()
        try:
            async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                assert (await request(proxy, port, scheme)).endswith(b"host")
                authority.rule(
                    namespace=NetworkNamespace.HOST,
                    port=port,
                    level=PermissionLevel.NONE,
                )
                assert (await request(proxy, port, scheme)).endswith(b"host")
                assert len(requests) == 2
                authority.network = False
                authority.approval = ApprovalPolicy.NEVER
                if scheme == "https":
                    with pytest.raises(asyncio.IncompleteReadError):
                        await request(proxy, port, scheme)
                else:
                    assert await request(proxy, port, scheme) == b""
                assert len(requests) == 2
                denial = proxy.take_denial()
                assert denial is not None and denial.refusal is not None
                for requirements, ownership in authority.seen:
                    assert not ownership
                    assert requirements == (
                        PermissionRequirement(
                            object=NetworkEndpointPermissionObject(
                                instance_id=INSTANCE,
                                namespace=NetworkNamespace.HOST,
                                host="127.0.0.1",
                                port=port,
                            ),
                            level=PermissionLevel.READ_WRITE,
                        ),
                    )
        finally:
            await proxy.close()


@pytest.mark.anyio
async def test_a_stored_task_rule_does_not_authorize_browser_host_transport():
    authority = Authority()
    authority.network = False
    authority.approval = ApprovalPolicy.NEVER
    proxy = BrowserNetworkProxy(
        TaskEgressAuthority(admission=authority, instance_id=INSTANCE),
        browser_id="host-proxy",
    )
    async with origin() as (port, requests):
        authority.rule(
            namespace=NetworkNamespace.TASK,
            port=port,
            level=PermissionLevel.READ_WRITE,
        )
        await proxy.open()
        try:
            async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                assert await request(proxy, port, "http") == b""
                assert requests == []
                assert proxy.take_denial() is not None
        finally:
            await proxy.close()


class _EndedCall:
    """The call whose action still runs in the browser, recorded as ended."""

    def __init__(self):
        self.asked = 0

    async def require_permissions(self, requirements, *, reason, ownership=()):
        self.asked += 1
        raise ContextAccessDenied("Context call operation is not live")


class _Lineage(HeldContexts):
    def __init__(self, authority):
        self.record = ContextRecord(
            context_id=OWNER,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Browser proxy",
            instructions="",
        )
        super().__init__((HeldContext(self.record),))
        self.authority = authority

    async def lineage(self, context_id):
        return await self.authority.lineage(context_id)


@pytest.mark.anyio
@pytest.mark.parametrize("network", [True, False])
async def test_a_request_whose_call_ends_before_its_admission_is_the_pages_own(
    network,
):
    """It is admitted by what the Context may do now, and is not dropped."""

    authority = Authority()
    authority.network = network
    authority.approval = ApprovalPolicy.NEVER
    call = _EndedCall()
    contexts = _Lineage(authority)
    proxy = BrowserNetworkProxy(
        TaskEgressAuthority(
            admission=CallNetworkAdmission(
                call=call,
                operation_id=OperationId("evaluate"),
                context=ContextNetworkAdmission(
                    context_id=OWNER,
                    approval_grants=HostApprovalGrants(),
                    contexts=contexts,
                    live_permissions=ContextOwnedPermissions(
                        ContextLivePermissions(OWNER, contexts),
                        ContextAdmissionCoordinator(),
                    ),
                    resource_is_open=lambda: False,
                ),
            ),
            instance_id=INSTANCE,
        ),
        browser_id="host-proxy",
    )
    async with origin() as (port, requests):
        await proxy.open()
        try:
            async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                with proxy.action():
                    answer = await request(proxy, port, "http")
        finally:
            await proxy.close()
    assert call.asked == 1
    assert answer.endswith(b"host") is network
    assert len(requests) == network
    assert (proxy.take_denial() is None) is network
