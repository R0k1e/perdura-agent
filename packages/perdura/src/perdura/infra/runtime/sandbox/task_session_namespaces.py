"""The namespaces one Shell session enters, and their shared lifetime.

A session has at most one copy-on-write Host home lease and at most one
transparent network gateway. Both are namespace memberships a process must
already hold before it becomes bash, and both die with the session, so they are
acquired, rendered and released as one value rather than as two independently
managed resources.

When a gateway exists it is the entry: it was created inside the Task user
namespace the home lease owns, so its descriptor set already contains the
lease's and entering it twice would be the same membership twice.
"""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, replace

from perdura.abi.execution.network import (
    NetworkDestinationRequirement,
    NetworkEgressPort,
)
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.plugin.permission_refusal import PermissionRefusal
from perdura.infra.runtime.sandbox.filesystem_launch_lease import (
    NativeFilesystemLaunchLease,
)
from perdura.infra.runtime.sandbox.network_egress import (
    TaskEgressAuthority,
    TaskSessionEgressRouter,
)
from perdura.infra.runtime.sandbox.network_gateway import (
    TaskNetworkGateway,
    TaskSessionHttpEgressProxy,
)
from perdura.infra.runtime.sandbox.process_home import ProcessHomeLease
from perdura.infra.runtime.sandbox.task_namespace_entry import NamespaceCredential


@dataclass(frozen=True)
class TaskSessionNamespaces:
    """What one Shell session's processes must enter, and what closes with it."""

    process_home: ProcessHomeLease | None = None
    gateway: TaskNetworkGateway | None = None
    http_egress_proxy: TaskSessionHttpEgressProxy | None = None
    egress_router: TaskSessionEgressRouter | None = None
    network_injections: tuple[NetworkDestinationRequirement, ...] = ()
    runtime_cache_hold: ExitStack | None = None
    filesystem_lease: NativeFilesystemLaunchLease | None = None
    inherits_construction_filesystem: bool = False

    def with_filesystem(
        self,
        lease: NativeFilesystemLaunchLease,
        *,
        process_boundary: ResolvedProcessBoundary,
    ) -> TaskSessionNamespaces:
        return replace(
            self,
            filesystem_lease=lease,
            inherits_construction_filesystem=(
                process_boundary.kind is ProcessBoundaryKind.BWRAP
                and not process_boundary.isolation_released
            ),
        )

    @property
    def filesystem(self) -> NativeFilesystemLaunchLease:
        lease = self.filesystem_lease
        if lease is None:
            raise RuntimeError("Shell launch requires its own filesystem lease")
        return lease

    def require_current(self) -> None:
        lease = self.filesystem_lease
        if lease is not None:
            lease.require_current()

    @property
    def pass_fds(self) -> tuple[int, ...]:
        gateway = self.gateway
        if gateway is not None:
            namespace_fds = gateway.pass_fds
        else:
            lease = self.process_home
            namespace_fds = () if lease is None else lease.pass_fds
        filesystem = self.filesystem_lease
        filesystem_fds = (
            ()
            if filesystem is None
            else filesystem.pass_fds
            if self.inherits_construction_filesystem
            else ()
            if filesystem.cwd_descriptor is None
            else (filesystem.cwd_descriptor,)
        )
        return tuple(
            dict.fromkeys(
                (
                    *namespace_fds,
                    *filesystem_fds,
                )
            )
        )

    @property
    def runtime_environment(self) -> dict[str, str]:
        gateway = self.gateway
        if gateway is not None:
            return gateway.proxy_environment
        proxy = self.http_egress_proxy
        return {} if proxy is None else proxy.proxy_environment

    @property
    def http_egress_proxy_port(self) -> int | None:
        """The loopback port a Seatbelt Shell reaches its egress proxy on."""

        proxy = self.http_egress_proxy
        return None if proxy is None else proxy.port

    def wrap(self, argv: tuple[str, ...] | list[str]) -> tuple[str, ...]:
        # The persistent Shell's entry helper must enter the Task-owned user
        # namespace as its namespace-setup credential. The BoundarySandbox
        # command it then execs still applies the ordinary command identity;
        # this is distinct from the one-shot sudo credential below.
        return self.wrap_with_credential(argv, credential=NamespaceCredential.ELEVATED)

    def wrap_with_credential(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        credential: NamespaceCredential,
    ) -> tuple[str, ...]:
        gateway = self.gateway
        if gateway is not None:
            return gateway.wrap(argv, credential=credential)
        lease = self.process_home
        return tuple(argv) if lease is None else lease.wrap(argv, credential=credential)

    def begin_network_invocation(self, operation_id: str) -> None:
        gateway = self.gateway
        if gateway is not None:
            gateway.ledger.open_invocation(operation_id)
            return
        proxy = self.http_egress_proxy
        if proxy is not None:
            proxy.ledger.open_invocation(operation_id)

    def has_open_network_invocation(self) -> bool:
        gateway = self.gateway
        if gateway is not None:
            return gateway.ledger.has_open_invocation()
        proxy = self.http_egress_proxy
        return proxy is not None and proxy.ledger.has_open_invocation()

    def refresh_network_egress(self, authority: NetworkEgressPort) -> None:
        router = self.egress_router
        if router is None:
            return
        # The traffic of a command that outlives the call which started it is
        # its own: it keeps the Context's current network permission for as long
        # as any invocation in these namespaces still runs, whichever call or
        # command came last.
        route = (
            authority.live_or_resource_background(self.has_open_network_invocation)
            if isinstance(authority, TaskEgressAuthority)
            else authority
        )
        if not isinstance(route, TaskEgressAuthority):
            raise TypeError(
                "task_session_namespaces.py:TaskSessionNamespaces."
                "refresh_network_egress: expected TaskEgressAuthority; "
                f"actual={type(route).__qualname__}"
            )
        router.refresh_task_authority(route)

    def close_network_invocation(
        self, operation_id: str
    ) -> tuple[PermissionRefusal, ...]:
        gateway = self.gateway
        if gateway is not None:
            return gateway.ledger.close_invocation(operation_id)
        proxy = self.http_egress_proxy
        return () if proxy is None else proxy.ledger.close_invocation(operation_id)

    async def aclose(self) -> None:
        gateway = self.gateway
        proxy = self.http_egress_proxy
        lease = self.process_home
        try:
            if gateway is not None:
                await gateway.aclose()
        finally:
            try:
                if proxy is not None:
                    await proxy.aclose()
            finally:
                try:
                    if self.filesystem_lease is not None:
                        self.filesystem_lease.close()
                finally:
                    try:
                        if lease is not None:
                            await lease.release()
                    finally:
                        if self.runtime_cache_hold is not None:
                            self.runtime_cache_hold.close()


NO_TASK_SESSION_NAMESPACES = TaskSessionNamespaces()
"""A session that enters nothing: no Host home view and no gateway."""


__all__ = ["NO_TASK_SESSION_NAMESPACES", "TaskSessionNamespaces"]
