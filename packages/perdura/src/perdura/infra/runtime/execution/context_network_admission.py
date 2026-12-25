"""Admit a long-lived resource's own network activity under its Context's permissions.

A Browser page, or a process a Shell session spawned, goes on requesting after
the Step that started it ends. That activity belongs to the resource, not to an
execution: it is admitted while the resource is still open, under the owning
Context's current permissions, and it never asks a person. No Step, Run phase,
attempt, pause, cancellation or goal outcome gates it, so a paused Context's
page keeps its network. Closing the resource, or revoking the permission, ends
it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.execution.verified_route import GrantedObject
from perdura.abi.plugin.network_permission import (
    NetworkPermissionAdmission,
    OngoingOperationAdmissionPort,
)
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    PermissionDeniedError,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_runtime_queries import ContextQuestions
from perdura.infra.runtime.context_live_permissions import ContextOwnedPermissions
from perdura.infra.runtime.object_grant import grant_objects, unwrap_grant
from perdura.kernel.communication.card_queries import allowed_once_for_call
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    bind_approval_grants,
    note_allow_once,
)
from perdura.kernel.context.reads import ContextRows
from perdura.primitive.identities import ContextId, OperationId

type HeldEndpoints = Callable[[], frozenset[tuple[str, int]]]


def _nothing_held() -> frozenset[tuple[str, int]]:
    return frozenset()


def _held_entries(
    requirements: tuple[PermissionRequirement, ...], held: HeldEndpoints
) -> tuple[AlwaysAllowEntry, ...]:
    """What a resource holds of these endpoints, as the Allow once it took."""

    endpoints = held()
    return tuple(
        AlwaysAllowEntry(
            kind=EscalationKind.NETWORK,
            target=f"{requirement.object.host}:{requirement.object.port}",
        )
        for requirement in requirements
        if isinstance(requirement.object, NetworkEndpointPermissionObject)
        and (requirement.object.host, requirement.object.port) in endpoints
    )


class NetworkContexts(ContextQuestions, Protocol):
    def read_at_once[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        """The same as `read`, for a caller that cannot wait."""
        ...


@dataclass(frozen=True)
class ContextNetworkAdmission:
    context_id: ContextId
    approval_grants: HostApprovalGrants
    contexts: NetworkContexts
    live_permissions: ContextOwnedPermissions
    resource_is_open: Callable[[], bool]
    # The endpoints the resource holds from an Allow once its opening took.
    held: HeldEndpoints = _nothing_held

    def while_open(
        self, resource_is_open: Callable[[], bool]
    ) -> ContextNetworkAdmission:
        """The same Context's authority, owned by one resource's lifetime."""

        return replace(self, resource_is_open=resource_is_open)

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
    ) -> GrantedObject:
        del reason

        async def resolve() -> None:
            if not self.resource_is_open():
                raise PermissionUnavailableError(
                    requirements, reason=PermissionUnavailableReason.SOURCE_NOT_LIVE
                )
            state = await self.contexts.now(self.context_id)
            try:
                with bind_approval_grants(
                    self.approval_grants,
                    str(self.context_id),
                    state.record.permission_goal_epoch,
                ):
                    note_allow_once(_held_entries(requirements, self.held))
                    decision = await self.live_permissions.resolve(
                        requirements, ownership=ownership
                    )
            except PermissionError as error:
                # A closed lineage is the Context ending, which ends its resources.
                raise PermissionUnavailableError(
                    requirements, reason=PermissionUnavailableReason.SOURCE_NOT_LIVE
                ) from error
            if decision.structural or not decision.permits_effect:
                raise PermissionDeniedError(
                    tuple(dict.fromkeys((*decision.denied, *decision.missing)))
                    or requirements,
                    refusal=decision.refusal,
                )

        granted = unwrap_grant(
            await grant_objects(
                resolve,
                requirements,
                revision=(
                    await self.contexts.now(self.context_id)
                ).record.permission_goal_epoch,
            )
        )
        # The connection opened under this stays while the resource holds it.
        note_allow_once(_held_entries(requirements, self.held))
        return granted


@dataclass(frozen=True)
class CallNetworkAdmission:
    """One call's own traffic, asked through that call's card.

    A page or a process the call opened goes on under its Context's admission:
    at once for the resource's own requests, and for the call's traffic once
    the call is no longer live.
    """

    call: NetworkPermissionAdmission
    operation_id: OperationId
    context: ContextNetworkAdmission
    falls_back: bool = False

    def for_operation(self, operation_id: str) -> CallNetworkAdmission:
        """The same authority, asking through the ongoing Operation the call
        started: while that Operation and its code are live, its traffic is
        still the call's to ask for."""

        call = self.call
        if not isinstance(call, OngoingOperationAdmissionPort):
            return self
        return replace(
            self,
            call=call.for_operation(operation_id),
            operation_id=OperationId(operation_id),
        )

    def holding(self, held: HeldEndpoints) -> CallNetworkAdmission:
        """The same authority, admitting what the resource holds.

        Only a call of code holds: a person allowed its page once, and
        nothing else stands for that answer once the call has ended.
        """

        return replace(self, context=replace(self.context, held=held))

    def allowed_once(self) -> frozenset[tuple[str, int]]:
        endpoints: set[tuple[str, int]] = set()
        for entry in self.context.contexts.read_at_once(
            self.context.context_id, self._allowed_once
        ):
            host, _, port = entry.target.rpartition(":")
            if entry.kind is EscalationKind.NETWORK and host and port.isdigit():
                endpoints.add((host, int(port)))
        return frozenset(endpoints)

    def _allowed_once(self, rows: ContextRows) -> tuple[AlwaysAllowEntry, ...]:
        return allowed_once_for_call(rows, self.operation_id)

    def resource_background(
        self, resource_is_open: Callable[[], bool]
    ) -> ContextNetworkAdmission:
        return self.context.while_open(resource_is_open)

    def live_or_resource_background(
        self, resource_is_open: Callable[[], bool]
    ) -> CallNetworkAdmission:
        return replace(
            self, context=self.context.while_open(resource_is_open), falls_back=True
        )

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
    ) -> GrantedObject:
        # A page's or a process's connection is served in its own task, where
        # the Allow once its call took is not bound: read it from the card.
        note_allow_once(
            (
                *await self.context.contexts.read(
                    self.context.context_id, self._allowed_once
                ),
                *_held_entries(requirements, self.context.held),
            )
        )
        try:
            return await self.call.require_permissions(
                requirements, reason=reason, ownership=ownership
            )
        except (
            ContextAccessDenied,
            ContextCommandRefused,
            PermissionUnavailableError,
        ) as refusal:
            if not self.falls_back or (
                isinstance(refusal, PermissionUnavailableError)
                and refusal.reason is not PermissionUnavailableReason.SOURCE_NOT_LIVE
            ):
                raise
        return await self.context.require_permissions(
            requirements, reason=reason, ownership=ownership
        )
