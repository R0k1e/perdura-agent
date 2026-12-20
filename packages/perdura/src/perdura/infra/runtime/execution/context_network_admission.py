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
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.verified_route import GrantedObject
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.infra.runtime.context_live_permissions import ContextOwnedPermissions
from perdura.infra.runtime.object_grant import grant_objects, unwrap_grant
from perdura.kernel.context.permissions import HostApprovalGrants, bind_approval_grants
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId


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

    def resource_background(
        self, resource_is_open: Callable[[], bool]
    ) -> ContextNetworkAdmission:
        return self.while_open(resource_is_open)

    def live_or_resource_background(
        self, resource_is_open: Callable[[], bool]
    ) -> ContextNetworkAdmission:
        """A Context's own call and its resource share the Context's authority."""

        return self.while_open(resource_is_open)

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
