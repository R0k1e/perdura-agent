"""Registered Web request preparation with real native state and current policy.

Only HTTP transport is replaceable. Native operation admission, secret records,
filesystem capabilities and every permission decision use production authorities.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from perdura.abi.execution.network import (
    NetworkDestinationRequirement,
    NetworkEgressPort,
    NetworkHttpAccess,
    NetworkHttpRequestHead,
)
from perdura.abi.plugin.host_egress import http_destination
from perdura.abi.plugin.network_permission import NetworkPermissionAdmission
from perdura.abi.plugin.permission import (
    PermissionLevel,
)
from perdura.infra.plugin.context_package_materialization import (
    ContextPluginRuntimeView,
)
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.kernel.context.resolution import (
    ResolvedContext,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    ContextId,
    RunId,
)

from helpers.builtin_plugins import builtin_registry
from helpers.network_egress import TransportBackedEgress


class _WebBuiltinMaterializer:
    """The real standard-plugin registry, with no additional Context packages."""

    def __init__(self):
        dispatcher = VFSDispatcher()
        self.view = ContextPluginRuntimeView(
            builtin_registry(),
            RuntimeDriverRegistry(dispatcher, browser_driver=None),
            dispatcher,
            (),
        )

    async def ensure(self, configuration: ResolvedContext) -> None:
        if any(plugin.binding is not None for plugin in configuration.plugins):
            raise ValueError(
                "Web fixture does not materialize additional Context packages"
            )

    def runtime_for(self, configuration: ResolvedContext) -> ContextPluginRuntimeView:
        return self.view

    def materialized_runtime(
        self, configuration: ResolvedContext
    ) -> ContextPluginRuntimeView | None:
        return self.view

    async def release_run(
        self, configuration: ResolvedContext, context_id: ContextId, run_id: RunId
    ) -> None:
        await self.view.driver_registry.release_run(context_id, run_id)

    async def release_views(self, context_id: ContextId) -> None:
        await self.view.driver_registry.release_context(context_id)


class AuthorizedTransportEgress(NetworkEgressPort):
    """A recording transport behind the same canonical admission as real egress."""

    def __init__(
        self, transport: httpx.AsyncBaseTransport, admission: NetworkPermissionAdmission
    ):
        self.transport = transport
        self.authority = TaskEgressAuthority(
            admission=admission,
            instance_id=LOCAL_INSTANCE_ID,
        )

    @property
    def policy(self):
        return self.authority.policy

    def with_admission(
        self, admission: NetworkPermissionAdmission
    ) -> NetworkEgressPort:
        return AuthorizedTransportEgress(self.transport, admission)

    async def authorize(self, destination: NetworkDestinationRequirement):
        await self.authority.authorize(destination)

    @asynccontextmanager
    async def open_http(self, head: NetworkHttpRequestHead, body: AsyncIterator[bytes]):
        await self.authority.authorize(
            http_destination(head.url),
            level=PermissionLevel.READ
            if head.access is NetworkHttpAccess.READ
            else PermissionLevel.READ_WRITE,
        )
        async with TransportBackedEgress(self.transport).open_http(
            head, body
        ) as exchange:
            yield exchange

    def open_tcp(self, destination: NetworkDestinationRequirement):
        # This fixture replaces HTTP only. Raw connections retain real authority.
        return self.authority.open_tcp(destination)
