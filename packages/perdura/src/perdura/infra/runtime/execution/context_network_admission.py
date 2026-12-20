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

from perdura.abi.execution.verified_route import GrantedObject
from perdura.abi.plugin.network_permission import NetworkPermissionAdmission
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.infra.runtime.context_live_permissions import ContextOwnedPermissions
from perdura.infra.runtime.object_grant import grant_objects, unwrap_grant
from perdura.kernel.communication.interaction_commands import (
    allowed_once_for_code_call,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    bind_approval_grants,
    note_allow_once,
)
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, OperationId


class ResidentContextStates(Protocol):
    def resident_state(self, context_id: ContextId) -> ContextState: ...


@dataclass(frozen=True)
class ContextNetworkAdmission:
    context_id: ContextId
    approval_grants: HostApprovalGrants
    contexts: ResidentContextStates
    live_permissions: ContextOwnedPermissions
    resource_is_open: Callable[[], bool]

    def while_open(
        self, resource_is_open: Callable[[], bool]
    ) -> ContextNetworkAdmission:
        """The same Context's authority, owned by one resource's lifetime."""

        return ContextNetworkAdmission(
            self.context_id,
            self.approval_grants,
            self.contexts,
            self.live_permissions,
            resource_is_open,
        )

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
            state = self.contexts.resident_state(self.context_id)
            try:
                with bind_approval_grants(
                    self.approval_grants,
                    str(self.context_id),
                    state.record.permission_goal_epoch,
                    workspace=state.workspace_grants,
                ):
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

        return unwrap_grant(
            await grant_objects(
                resolve,
                requirements,
                revision=self.contexts.resident_state(
                    self.context_id
                ).record.permission_goal_epoch,
            )
        )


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
            allowed_once_for_code_call(
                self.context.contexts.resident_state(self.context.context_id),
                self.operation_id,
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
