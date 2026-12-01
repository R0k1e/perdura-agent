"""Explicit endpoint routes attached to one admitted Run residency."""

from typing import Protocol

from perdura.abi.execution.network import TaskSessionNetworkRoutes
from perdura.kernel.execution.directives import RunActivation


class RunSessionNetworkRouteResolver(Protocol):
    def __call__(self, *, activation: RunActivation) -> TaskSessionNetworkRoutes: ...


def no_run_session_network_routes(
    *, activation: RunActivation
) -> TaskSessionNetworkRoutes:
    """The Host has not injected additional endpoints for this Run."""
    return TaskSessionNetworkRoutes()
