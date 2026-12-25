"""The connections this Host holds open for its Contexts, and what ends them.

A request, a download, a page or a shell process goes on after the code that
started it, and its connection is admitted once, when it opens. When the
Context's authority changes, each open connection is judged again: one whose
own destination is no longer allowed is closed, and every other one stays.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from anyio import CancelScope
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.permission import PermissionDeniedError, PermissionRequirement
from perdura.abi.plugin.permission_refusal import permission_refusal
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    bind_approval_grants,
    current_allow_once,
)
from perdura.primitive.identities import ContextId

_TAKEN_BACK = "The permission for this connection was taken back, so it was closed."


@dataclass(eq=False)
class _Connection:
    requirement: PermissionRequirement
    # What a person allowed once for the call that opened it.
    once: tuple[AlwaysAllowEntry, ...]
    # The last change of authority its admission had seen.
    seen: int
    scope: CancelScope = field(default_factory=CancelScope)
    refused: bool = False


@dataclass
class _ContextConnections:
    changes: int = 0
    held: set[_Connection] = field(default_factory=set)


class OpenConnections:
    """Every Context's open connections, by the destination each was allowed."""

    def __init__(self) -> None:
        self._contexts: dict[ContextId, _ContextConnections] = {}

    def _of(self, context_id: ContextId) -> _ContextConnections:
        return self._contexts.setdefault(context_id, _ContextConnections())

    @asynccontextmanager
    async def admitted(
        self,
        context_id: ContextId,
        destination: NetworkDestinationRequirement,
        requirement: PermissionRequirement,
        authorize: Callable[[], Awaitable[None]],
    ) -> AsyncIterator[None]:
        """Hold one connection from its admission until it closes.

        A change of authority during the admission asks for it again, so none
        falls between the two.
        """

        connections = self._of(context_id)
        while True:
            seen = connections.changes
            await authorize()
            if seen == connections.changes:
                break
        connection = _Connection(requirement, current_allow_once(), seen)
        connections.held.add(connection)
        try:
            with connection.scope:
                yield
        finally:
            connections.held.discard(connection)
        if connection.refused:
            denied = PermissionDeniedError((requirement,), refusal=_TAKEN_BACK)
            raise NetworkEgressDenied(
                str(denied), refusal=permission_refusal(denied), destination=destination
            )

    def authority_changed(self, context_id: ContextId) -> bool:
        """Note a possible change; whether a connection has to be judged."""

        connections = self._of(context_id)
        connections.changes += 1
        return bool(connections.held)

    def end_refused(self, context_id: ContextId, policy: CurrentFilePolicy) -> None:
        """Close what `policy`, read after the last change, no longer allows."""

        connections = self._of(context_id)
        for connection in tuple(connections.held):
            if connection.seen == connections.changes:
                # Its admission read an authority at least as new.
                continue
            connection.seen = connections.changes
            if not _allows(policy, connection):
                connection.refused = True
                connection.scope.cancel()


def _allows(policy: CurrentFilePolicy, connection: _Connection) -> bool:
    # Bound to no grants of its own, so judging spends no Allow once.
    with bind_approval_grants(
        HostApprovalGrants(), str(policy.context_id), policy.goal_epoch
    ):
        return (
            policy.model_copy(update={"granted": connection.once})
            .resolve((connection.requirement,))
            .permits_effect
        )


__all__ = ["OpenConnections"]
