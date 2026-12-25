"""The connections this Host holds open for its Contexts, and what ends them.

A request, a download, a page or a shell process goes on after the code that
started it, and its connection is admitted once, when it opens. When the
Context's authority may have changed, each open connection is judged again: one
whose own destination is no longer allowed is closed, and every other one stays.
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
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    bind_approval_grants,
    current_allow_once,
)
from perdura.primitive.identities import ContextId

_TAKEN_BACK = "The permission for this connection was taken back, so it was closed."
_UNREADABLE = (
    "The permission for this connection could not be read again, so it was closed."
)


@dataclass(eq=False)
class _Connection:
    requirement: PermissionRequirement
    # What a person allowed once for the call that opened it.
    once: tuple[AlwaysAllowEntry, ...]
    # The last possible change of authority it was admitted or judged after.
    seen: int
    # The policy that allowed it when it was last judged.
    allowed_by: CurrentFilePolicy | None = None
    refusal: str = ""
    scope: CancelScope = field(default_factory=CancelScope)


@dataclass
class _ContextConnections:
    changes: int = 0
    held: set[_Connection] = field(default_factory=set)
    policy: CurrentFilePolicy | None = None


class OpenConnections:
    """Every Context's open connections, by the destination each was allowed."""

    def __init__(
        self, current_policy: Callable[[ContextId], Awaitable[CurrentFilePolicy]]
    ) -> None:
        self._current_policy = current_policy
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

        A possible change during the admission has it judged once more, after it
        is held: that judgement reads every change before it, and each later
        change finds the connection held. So none falls between the two.
        """

        connections = self._of(context_id)
        before = connections.changes
        await authorize()
        connection = _Connection(requirement, current_allow_once(), connections.changes)
        connections.held.add(connection)
        try:
            if connection.seen != before:
                _judge(connection, await self._policy(context_id))
                if connection.refusal:
                    raise _closed(connection, destination)
            with connection.scope:
                yield
        finally:
            connections.held.discard(connection)
        # One whose work ended before the cancellation reached it is complete.
        if connection.scope.cancelled_caught:
            raise _closed(connection, destination)

    async def authority_changed(self, context_id: ContextId) -> None:
        """Close what is no longer allowed after a possible change."""

        connections = self._of(context_id)
        connections.changes += 1
        # Several of these may read at once, and end in another order.
        change = connections.changes
        if not connections.held:
            return
        policy = await self._policy(context_id)
        for connection in tuple(connections.held):
            if connection.seen < change:
                connection.seen = change
                _judge(connection, policy)

    async def _policy(self, context_id: ContextId) -> CurrentFilePolicy | None:
        """The current policy, None when the Context has no authority to read.

        Most changes of a Context leave its policy equal, and then the one kept
        here is returned, so nothing is resolved again for them.
        """

        connections = self._of(context_id)
        try:
            policy = await self._current_policy(context_id)
        except (ContextCommandRefused, ContextRuntimeUnavailableError, PermissionError):
            return None
        if connections.policy != policy:
            connections.policy = policy
        return connections.policy


def _judge(connection: _Connection, policy: CurrentFilePolicy | None) -> None:
    """Close the connection unless `policy` allows it."""

    if policy is None:
        connection.refusal = _UNREADABLE
    elif connection.allowed_by is policy:
        return
    elif _allows(policy, connection):
        connection.allowed_by = policy
        return
    else:
        connection.refusal = _TAKEN_BACK
    connection.scope.cancel()


def _closed(
    connection: _Connection, destination: NetworkDestinationRequirement
) -> NetworkEgressDenied:
    denied = PermissionDeniedError(
        (connection.requirement,), refusal=connection.refusal
    )
    return NetworkEgressDenied(
        str(denied), refusal=permission_refusal(denied), destination=destination
    )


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
