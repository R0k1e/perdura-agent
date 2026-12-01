"""Current Context authority for an already prepared durable IM destination."""

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.app.native_delivery_reference import NativeDeliveryReference
from perdura.kernel.communication.messages import (
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.delivery.models import DeliveryRecord
from perdura.primitive.identities import ContextId

type IMDeliveryAuthorizer = Callable[
    [ContextId, MessagingAccountPermissionObject, str, NativeDeliveryReference | None],
    Awaitable[None],
]


class IMDeliveryLineagePort(Protocol):
    def current_delivery(
        self, reference: NativeDeliveryReference
    ) -> AbstractAsyncContextManager[tuple[DeliveryRecord, ContextLineage]]: ...

    def current_lineage(
        self, context_id: ContextId
    ) -> AbstractAsyncContextManager[ContextLineage]: ...


@dataclass(frozen=True)
class IMDeliveryUseCases:
    configurations: IMDeliveryLineagePort

    async def authorize(
        self,
        context_id: ContextId,
        account: MessagingAccountPermissionObject,
        counterpart_id: str,
        native_delivery: NativeDeliveryReference | None = None,
    ) -> None:
        """Resolve the sender's current lineage, without replacing any target."""
        requirements = (
            PermissionRequirement(object=account, level=PermissionLevel.READ_WRITE),
            PermissionRequirement(
                object=MessagingCounterpartPermissionObject(
                    instance_id=account.instance_id,
                    account=account,
                    counterpart_kind=MessagingCounterpartKind.CHAT,
                    counterpart_id=counterpart_id,
                ),
                level=PermissionLevel.READ_WRITE,
            ),
        )
        async with AsyncExitStack() as release:
            ownership: tuple[PermissionRequirement, ...] = ()
            if native_delivery is None:
                lineage = await release.enter_async_context(
                    self.configurations.current_lineage(context_id)
                )
            else:
                record, lineage = await release.enter_async_context(
                    self.configurations.current_delivery(native_delivery)
                )
                target = record.provider_target
                if (
                    native_delivery.context_id != context_id
                    or not isinstance(target, ImDeliveryTarget)
                    or not isinstance(target.binding, PreparedAccountDeliveryBinding)
                    or target.binding.account != account
                    or (target.setup_person or target.chat_id) != counterpart_id
                ):
                    raise PermissionError(
                        "IM attempt differs from its canonical queued effect"
                    )
                ownership = requirements
            decision = resolve_context_permissions(
                lineage,
                requirements,
                goal_epoch=lineage.nodes[-1].permission_goal_epoch,
                ownership=ownership,
            )
            if decision.denied:
                raise PermissionDeniedError(
                    decision.denied,
                    writable_roots_only=decision.writable_roots_only,
                    refusal=decision.refusal,
                )
            if decision.missing:
                raise PermissionUnavailableError(
                    decision.missing,
                    reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                )
