"""Explicit endpoint routes the Host attaches to one Context's Task sessions."""

from typing import Protocol

from perdura.abi.execution.network import TaskSessionNetworkRoutes
from perdura.primitive.identities import ContextId


class SessionNetworkRouteResolver(Protocol):
    def __call__(self, *, context_id: ContextId) -> TaskSessionNetworkRoutes: ...


def no_session_network_routes(*, context_id: ContextId) -> TaskSessionNetworkRoutes:
    """The Host has not injected additional endpoints for this Context."""
    del context_id
    return TaskSessionNetworkRoutes()
