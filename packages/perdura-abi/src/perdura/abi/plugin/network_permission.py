"""Canonical endpoint requirements derived by the actual egress owner."""

from collections.abc import Callable
from typing import Protocol, runtime_checkable

from perdura.abi.execution.network import (
    TASK_LOCAL_HOST,
    NetworkDestinationRequirement,
    NetworkEgressPort,
)
from perdura.abi.execution.verified_route import GrantedObject
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.primitive.identities import InstanceId


class NetworkPermissionAdmission(Protocol):
    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
    ) -> GrantedObject: ...


@runtime_checkable
class NetworkPermissionBindingPort(Protocol):
    """Bind a Host-owned ongoing operation to the same actual network route."""

    def with_admission(
        self, admission: NetworkPermissionAdmission
    ) -> NetworkEgressPort: ...


@runtime_checkable
class ResourceNetworkAdmissionPort(Protocol):
    """An admission a long-lived resource may reuse for its own activity.

    A resource's own background activity is admitted while the resource is
    open, under its Context's current permissions, and never asks a person; no
    Step, Run phase, pause, cancellation or goal outcome gates it.
    """

    def resource_background(
        self, resource_is_open: Callable[[], bool]
    ) -> NetworkPermissionAdmission:
        """Only the resource's own activity, for as long as it is open."""
        ...

    def live_or_resource_background(
        self, resource_is_open: Callable[[], bool]
    ) -> NetworkPermissionAdmission:
        """This call's traffic while it is live, the resource's once it is not."""
        ...


@runtime_checkable
class OngoingOperationAdmissionPort(Protocol):
    """An admission a call can hand to the ongoing Operation it started."""

    def for_operation(self, operation_id: str) -> NetworkPermissionAdmission:
        """The same authority, asking through *operation_id*'s own card."""
        ...


@runtime_checkable
class OngoingOperationEgressPort(Protocol):
    """An egress route a call can hand to the ongoing Operation it started.

    A command a call spawned outlives the call; while the Operation that
    runs it and the code that started it are live, its traffic asks through
    that Operation.
    """

    def for_operation(self, operation_id: str) -> NetworkEgressPort: ...


type HeldEndpoints = Callable[[], frozenset[tuple[str, int]]]
"""The ``(host, port)`` endpoints a resource holds now."""


@runtime_checkable
class HeldEndpointAdmissionPort(Protocol):
    """An admission that admits what a resource holds as the call that opened it."""

    def holding(self, held: HeldEndpoints) -> NetworkPermissionAdmission: ...

    def allowed_once(self) -> frozenset[tuple[str, int]]:
        """The endpoints a person allowed once on this call's own cards."""
        ...


@runtime_checkable
class HeldEndpointEgressPort(Protocol):
    """An egress route for a resource that holds endpoints.

    A browser page a person allowed once to reach a host holds that host until
    it goes to another or closes; its traffic there asks nobody again.
    """

    def holding(self, held: HeldEndpoints) -> NetworkEgressPort: ...

    def allowed_once(self) -> frozenset[tuple[str, int]]:
        """The endpoints a person allowed once on this call's own cards.

        Only these can a resource go on holding after the call.
        """
        ...


@runtime_checkable
class ResourceNetworkEgressPort(Protocol):
    """An egress route that carries a long-lived resource's own activity."""

    def resource_background(
        self, resource_is_open: Callable[[], bool]
    ) -> NetworkEgressPort:
        """The same route, admitted as :class:`ResourceNetworkAdmissionPort`."""
        ...

    def live_or_resource_background(
        self, resource_is_open: Callable[[], bool]
    ) -> NetworkEgressPort:
        """The same route, falling back to the resource's own admission."""
        ...


@runtime_checkable
class HostBrowserEgressProjectionPort(Protocol):
    """Project the actual Host browser transport without a Task-local grant."""

    def for_host_browser(self) -> NetworkEgressPort: ...


def refuse_unaddressable_destination(
    destination: NetworkDestinationRequirement,
) -> None:
    """Refuse a destination no Task reaches before any permission is asked.

    The sole structural refusal for that address class: every Task-facing
    prepare and every egress owner calls this instead of carrying an address
    block of its own, so no requirement and no approval card ever names it.
    """

    if destination.unaddressable_from_a_task:
        raise NetworkEgressDenied("This address class cannot be reached from a Task.")


def network_endpoint_requirement(
    destination: NetworkDestinationRequirement,
    *,
    instance_id: InstanceId,
    namespace: NetworkNamespace,
    level: PermissionLevel,
) -> PermissionRequirement:
    """The endpoint object one effect requires.

    A Task-namespace destination no Task can reach fails structurally here, so
    a prepared effect never carries a requirement its egress owner would refuse.
    """

    if namespace is NetworkNamespace.TASK:
        refuse_unaddressable_destination(destination)
    if destination.port is None:
        raise ValueError("An endpoint effect requires a concrete transport port")
    return PermissionRequirement(
        object=NetworkEndpointPermissionObject(
            instance_id=instance_id,
            namespace=namespace,
            host=TASK_LOCAL_HOST
            if namespace is NetworkNamespace.TASK
            and destination.names_task_network_environment
            else destination.host,
            port=destination.port,
        ),
        level=level,
    )
