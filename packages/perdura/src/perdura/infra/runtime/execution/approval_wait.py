"""Wait for posted sandbox-leaving cards without holding Context admission."""

import math
from collections.abc import Awaitable, Callable

import anyio
from perdura.abi.execution.effect_deadline import step_stop_remaining_seconds
from perdura.abi.execution.sandbox import AuthorizationWaitSuspended
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, boundary_refusal
from perdura.abi.execution.syscall_budget import RESERVE_SECONDS
from perdura.abi.execution.syscall_wait import bound_code_end
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalTermination,
)
from perdura.abi.plugin.permission import (
    PermissionCancelledError,
    PermissionDeniedError,
    PermissionDisclosureContext,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
    PermissionWaitDeferredError,
)
from perdura.abi.plugin.permission_presentation import (
    permission_level_label,
    permission_object_label,
)
from perdura.abi.plugin.provider_stream_liveness import (
    provider_stop_bound,
    provider_stop_marked,
    wait_for_provider_stop,
)
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextLogAdvanceSubscription,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.kernel.communication.interaction_commands import answered_for_the_goal
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
)
from perdura.kernel.communication.queries import interaction_response_for, message_by_id
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.operation_source import CodeRunCancelled
from perdura.kernel.context.permissions import note_allow_once, note_workspace_grants
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import MessageId


async def _receive_or_stop(subscription: ContextLogAdvanceSubscription) -> None:
    """Wait for the next commit, a Host stop or the end of the code that asks."""

    code_end = bound_code_end()
    if not provider_stop_bound() and code_end is None:
        await subscription.receive()
        return
    failure: Exception | None = None
    async with anyio.create_task_group() as group:

        async def receive() -> None:
            nonlocal failure
            try:
                await subscription.receive()
            except Exception as error:
                failure = error
            finally:
                group.cancel_scope.cancel()

        async def stopped() -> None:
            await wait_for_provider_stop(float("inf"))
            group.cancel_scope.cancel()

        async def code_ended(event: anyio.Event) -> None:
            await event.wait()
            group.cancel_scope.cancel()

        group.start_soon(receive)
        if provider_stop_bound():
            group.start_soon(stopped)
        if code_end is not None:
            group.start_soon(code_ended, code_end)
    if failure is not None and not provider_stop_marked():
        raise failure


def _code_has_ended() -> bool:
    event = bound_code_end()
    return event is not None and event.is_set()


def _suspended_with_its_code() -> AuthorizationWaitSuspended:
    return AuthorizationWaitSuspended(
        "the code that waited for this authorization ended before a decision"
    )


async def finish_posted_approvals(
    *,
    coordinator: ContextAdmissionCoordinator,
    snapshot: Callable[[], Awaitable[ContextState]],
    validate_source: Callable[[ContextState], None],
    subscription: ContextLogAdvanceSubscription,
    message_ids: tuple[MessageId, ...],
    requirements: tuple[PermissionRequirement, ...],
    disclosure: PermissionDisclosureContext,
    remember_always: Callable[[tuple[AlwaysAllowEntry, ...], str], Awaitable[None]]
    | None = None,
) -> None:
    """Wait outside admission until the pending call may continue.

    The admission lock is held only while reading. Allow once admits this
    call only. A task answer is held by the requesting Host for this
    Context's current goal. Always allow is persisted when
    ``remember_always`` is wired. Deny raises a final refusal that names the
    boundary and carries what the person told the Agent.

    A Host stop, or the end of the code that asks, suspends only this wait:
    the call and its card stay open, and a later decision continues the call.
    """

    pending = set(message_ids)
    answered: dict[
        MessageId,
        tuple[
            ApprovalDecision, ApprovalTermination | None, tuple[AlwaysAllowEntry, ...]
        ],
    ] = {}
    comments: list[str] = []
    remaining = step_stop_remaining_seconds()
    # A call made by a Step's code waits on behalf of code that the Step's own
    # compute deadline stops. The wait ends the syscall reserve before that
    # deadline, which covers settling the call, answering the sandbox and the
    # Step's exit, so the Step ends as waiting instead of being stopped. The
    # card stays pending.
    stop_waiting = (
        None
        if remaining is None
        else anyio.current_time() + max(0.0, remaining - RESERVE_SECONDS)
    )
    with anyio.CancelScope(
        deadline=math.inf if stop_waiting is None else stop_waiting
    ) as bound:
        while pending:
            if provider_stop_marked():
                raise AuthorizationWaitSuspended(
                    "host stop suspended the authorization wait before a decision"
                )
            async with coordinator.hold():
                state = await snapshot()
                try:
                    validate_source(state)
                except CodeRunCancelled as error:
                    raise _suspended_with_its_code() from error
                except (ContextCommandRefused, ContextAccessDenied) as error:
                    raise PermissionUnavailableError(
                        requirements,
                        disclosure=disclosure,
                        reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                    ) from error
                for message_id in tuple(pending):
                    response = interaction_response_for(state.communication, message_id)
                    covered = (
                        answered_for_the_goal(state, message_id)
                        if response is None
                        else None
                    )
                    if covered is not None:
                        answered[message_id] = (ApprovalDecision.APPROVE, None, covered)
                        pending.discard(message_id)
                        continue
                    if response is None or not isinstance(
                        response.content, InteractionResponseContent
                    ):
                        continue
                    body = response.content.response
                    if not isinstance(body, ApprovalResponse):
                        continue
                    posted = message_by_id(state.communication, message_id)
                    entries: tuple[AlwaysAllowEntry, ...] = ()
                    if (
                        posted is not None
                        and isinstance(posted.content, InteractionRequestContent)
                        and isinstance(posted.content.request, ApprovalRequest)
                    ):
                        request = posted.content.request
                        entries = (
                            request.always_allow
                            if body.decision is ApprovalDecision.DENY
                            else request.sandbox_entries_for(body)
                        )
                    answered[message_id] = (body.decision, body.termination, entries)
                    if body.decision is ApprovalDecision.DENY and body.comment.strip():
                        comments.append(body.comment.strip())
                    pending.discard(message_id)
                if any(
                    decision is ApprovalDecision.DENY
                    for decision, _termination, _entries in answered.values()
                ):
                    break
            if pending:
                # Read last: a Context that closed or works under another goal
                # ends the call, and an answer already given is taken.
                if _code_has_ended():
                    raise _suspended_with_its_code()
                await _receive_or_stop(subscription)
    if bound.cancelled_caught:
        raise PermissionWaitDeferredError(
            requirements,
            disclosure=disclosure,
            refusal="The wait for this authorization ended before a decision.",
        )
    if provider_stop_marked():
        raise AuthorizationWaitSuspended(
            "host stop suspended the authorization wait before its decision was applied"
        )
    denied = tuple(
        decision
        for decision, _termination, _entries in answered.values()
        if decision is ApprovalDecision.DENY
    )
    if denied:
        if any(
            termination is ApprovalTermination.CANCEL
            for decision, termination, _entries in answered.values()
            if decision is ApprovalDecision.DENY
        ):
            raise PermissionCancelledError(
                requirements,
                disclosure=disclosure,
                refusal="The operator cancelled this authorization request.",
            )
        kind_entries = tuple(
            entry
            for decision, _termination, entries in answered.values()
            if decision is ApprovalDecision.DENY
            for entry in entries
        )
        refusal = (
            boundary_refusal(kind_entries[0].kind, denied_by="deny")
            if kind_entries
            else _domain_denial_sentence(requirements)
        )
        if comments:
            refusal = f"{refusal} The person said: {' '.join(comments)}"
        raise PermissionDeniedError(
            requirements, disclosure=disclosure, refusal=refusal
        )
    # Allow once admits this call and spends its cards; a task or always
    # answer admits the current goal within the scope the person chose.
    note_allow_once(
        tuple(
            entry
            for decision, _termination, entries in answered.values()
            if decision is ApprovalDecision.APPROVE
            for entry in entries
        ),
        spent=tuple(
            str(message_id)
            for message_id, (decision, _termination, _entries) in answered.items()
            if decision is ApprovalDecision.APPROVE
        ),
    )
    note_workspace_grants(
        tuple(
            entry
            for decision, _termination, entries in answered.values()
            if decision is not ApprovalDecision.APPROVE
            for entry in entries
        )
    )
    durable = tuple(
        entry
        for decision, _termination, entries in answered.values()
        if decision is ApprovalDecision.ALWAYS
        for entry in entries
    )
    if durable and remember_always is not None:
        await remember_always(durable, ",".join(str(item) for item in message_ids))


def _domain_denial_sentence(requirements: tuple[PermissionRequirement, ...]) -> str:
    named = "; ".join(
        f"{permission_level_label(item.level)} of {permission_object_label(item.object)}"
        for item in requirements
    )
    if not named:
        return "The operator denied this request."
    return f"The operator denied {named}."
