"""The one entry point that grants object permissions: resolve once, wait once.

A call admission (a Step context, a network resource) resolves the requirements of
the objects it acts on a single time through ``grant_objects`` and receives a
``GrantedObject`` or a closed ``Refusal``. ``grant_with_approval`` is the one wait
loop: a needs-approval refusal ends the hold, waits outside it for the decision,
and grants again. An inner layer that acts on an object takes the granted
capability and resolves nothing itself.
"""

from collections.abc import Awaitable, Callable
from typing import NoReturn, Protocol

import anyio
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.execution.syscall import OperationAuthorizationState
from perdura.abi.execution.syscall_budget import (
    outside_the_syscall_ceiling_for_a_person,
)
from perdura.abi.execution.verified_route import (
    AdmissionLease,
    GrantedObject,
    Refusal,
    RefusalKind,
    mint_granted_object,
)
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.infra.runtime.execution.approval_wait import finish_posted_approvals
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ContextId, MessageId
from returns.result import Failure, Result, Success


class ApprovalSubscriber(ContextReads, Protocol):
    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...


async def grant_objects(
    resolve: Callable[[], Awaitable[None]],
    requirements: tuple[PermissionRequirement, ...],
    *,
    revision: object,
) -> Result[GrantedObject, Refusal]:
    """Resolve the requirements once and mint their capability.

    ``resolve`` is the single permission evaluation of the call: it returns when
    every requirement is granted and raises the refusal it found. A refusal is
    returned as a value; the caller turns it into an exception or a card.
    """
    try:
        await resolve()
    except PermissionDeniedError as error:
        return Failure(Refusal(RefusalKind.DENIED, detail=error.refusal, error=error))
    except PermissionUnavailableError as error:
        kind = (
            RefusalKind.SOURCE_NOT_LIVE
            if error.reason is PermissionUnavailableReason.SOURCE_NOT_LIVE
            else RefusalKind.NEEDS_APPROVAL
        )
        return Failure(Refusal(kind, error=error))
    except PermissionRequiredError as error:
        return Failure(Refusal(RefusalKind.NEEDS_APPROVAL, error=error))
    return Success(mint_granted_object(requirements, revision, AdmissionLease()))


def raise_refusal(refusal: Refusal) -> NoReturn:
    """Raise the error the refusal carries; its sentence is the refusal's own."""
    if refusal.error is not None:
        raise refusal.error
    raise PermissionError(refusal.sentence)


def unwrap_grant(result: Result[GrantedObject, Refusal]) -> GrantedObject:
    if isinstance(result, Success):
        return result.unwrap()
    raise_refusal(result.failure())


async def grant_with_approval[Granted](
    *,
    coordinator: ContextAdmissionCoordinator,
    contexts: ApprovalSubscriber,
    context_id: ContextId,
    validate_source: Callable[[RowReader], None],
    standing: Callable[[], tuple[AlwaysAllowEntry, ...]],
    code_end: anyio.Event | None,
    note: Callable[
        [tuple[MessageId, ...], OperationAuthorizationState], Awaitable[None]
    ],
    attempt: Callable[[], Awaitable[Granted]],
) -> Granted:
    """Run ``attempt`` under the hold, waiting outside it for a missing approval.

    ``attempt`` grants (and may claim the effect) and raises
    ``PermissionRequiredError`` after posting its card. The decision is read
    outside the hold; the attempt then runs again as a new boundary.
    """
    subscription = contexts.subscribe(context_id)
    try:
        while True:
            async with coordinator.hold():
                try:
                    return await attempt()
                except PermissionRequiredError as pending:
                    message_ids = pending.request_message_ids
                    pending_requirements = pending.requirements
                    pending_disclosure = pending.disclosure
                    await note(message_ids, OperationAuthorizationState.AWAITING)
            with outside_the_syscall_ceiling_for_a_person():
                await finish_posted_approvals(
                    coordinator=coordinator,
                    contexts=contexts,
                    context_id=context_id,
                    validate_source=validate_source,
                    subscription=subscription,
                    message_ids=message_ids,
                    requirements=pending_requirements,
                    disclosure=pending_disclosure,
                    standing=standing,
                    code_end=code_end,
                )
            async with coordinator.hold():
                await note(message_ids, OperationAuthorizationState.GRANTED)
    finally:
        await subscription.aclose()
