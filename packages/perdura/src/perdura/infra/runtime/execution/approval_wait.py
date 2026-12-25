"""Wait for posted sandbox-leaving cards without holding Context admission."""

from collections.abc import Callable
from typing import NamedTuple

import anyio
from perdura.abi.execution.sandbox import AuthorizationWaitSuspended
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, boundary_refusal
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalTermination,
)
from perdura.abi.plugin.permission import (
    PermissionCancelledError,
    PermissionDeniedError,
    PermissionDisclosureContext,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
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
from perdura.kernel.communication.card_queries import (
    approval_answer,
    approval_card,
    covered_by_a_standing_grant,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.operation_source import (
    CodeRunCancelled,
    NonInteractiveCallCannotAsk,
)
from perdura.kernel.context.permissions import note_allow_once, note_workspace_grants
from perdura.kernel.context.reads import ContextReads, ContextRows
from perdura.kernel.context.rows import MESSAGE, WORKSPACE_GRANTS
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ContextId, MessageId


async def _receive_or_stop(
    subscription: ContextLogAdvanceSubscription, code_end: anyio.Event | None
) -> None:
    """Wait for the next commit, a Host stop or the end of the code that asks."""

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


def _suspended_with_its_code() -> AuthorizationWaitSuspended:
    return AuthorizationWaitSuspended(
        "the code that waited for this authorization ended before a decision"
    )


class _Answer(NamedTuple):
    """What a card's answer says of one waiting call."""

    decision: ApprovalDecision
    termination: ApprovalTermination | None
    entries: tuple[AlwaysAllowEntry, ...]
    comment: str = ""


def _answer_to(rows: ContextRows, card_id: MessageId) -> _Answer | None:
    """The card's own answer; None while the card is open."""

    answer = approval_answer(rows, card_id)
    if answer is None:
        return None
    card = approval_card(rows.get(MESSAGE, str(card_id)))
    denied = answer.decision is ApprovalDecision.DENY
    entries: tuple[AlwaysAllowEntry, ...]
    if card is None:
        entries = ()
    elif denied:
        entries = card.request.always_allow
    else:
        chosen = card.request.sandbox_entries_for(answer)
        if answer.decision is ApprovalDecision.TASK:
            held = rows.get(WORKSPACE_GRANTS, "singleton")
            current = () if held is None else held.entries
            entries = tuple(item for item in chosen if item in current)
        else:
            entries = chosen
    return _Answer(
        answer.decision,
        answer.termination,
        entries,
        answer.comment.strip(),
    )


async def finish_posted_approvals(
    *,
    coordinator: ContextAdmissionCoordinator,
    contexts: ContextReads,
    context_id: ContextId,
    validate_source: Callable[[RowReader], None],
    subscription: ContextLogAdvanceSubscription,
    message_ids: tuple[MessageId, ...],
    requirements: tuple[PermissionRequirement, ...],
    disclosure: PermissionDisclosureContext,
    standing: Callable[[], tuple[AlwaysAllowEntry, ...]] = tuple,
    code_end: anyio.Event | None = None,
) -> None:
    """Wait outside admission until the pending call may continue.

    The admission lock is held only while reading. Allow once admits this
    call only. A task answer is held by the requesting Host for this
    Context's current goal. An answer for good grants nothing here: this call
    and later ones read its entry in Settings, which ``standing`` reads for
    a card that another answer covers. Deny raises a final refusal that names
    the boundary and carries what the person told the Agent.

    A Host stop, or the end of the code that asks (``code_end``, for a call
    that code waits for), suspends only this wait:
    the call and its card stay open, and a later decision continues the call.
    """

    pending = message_ids
    answered: dict[MessageId, _Answer] = {}

    def answers(rows: ContextRows) -> dict[MessageId, _Answer | None]:
        """Each card that waits no more; None for one the grants in force cover."""

        validate_source(rows)
        return {
            message_id: answer
            for message_id in pending
            if (answer := _answer_to(rows, message_id)) is not None
            or covered_by_a_standing_grant(rows, rows.context, message_id, standing())
        }

    while pending:
        if provider_stop_marked():
            raise AuthorizationWaitSuspended(
                "host stop suspended the authorization wait before a decision"
            )
        async with coordinator.hold():
            try:
                read = await contexts.read(context_id, answers)
            except CodeRunCancelled as error:
                raise _suspended_with_its_code() from error
            except NonInteractiveCallCannotAsk as error:
                raise PermissionUnavailableError(
                    requirements,
                    disclosure=disclosure,
                    reason=PermissionUnavailableReason.NON_INTERACTIVE,
                ) from error
            except (ContextCommandRefused, ContextAccessDenied) as error:
                raise PermissionUnavailableError(
                    requirements,
                    disclosure=disclosure,
                    reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                ) from error
            answered.update((item, answer) for item, answer in read.items() if answer)
            pending = tuple(item for item in pending if item not in read)
            if any(
                answer.decision is ApprovalDecision.DENY for answer in answered.values()
            ):
                break
        if pending:
            # Read last: a Context that closed or works under another goal
            # ends the call, and an answer already given is taken.
            if code_end is not None and code_end.is_set():
                raise _suspended_with_its_code()
            await _receive_or_stop(subscription, code_end)
    if provider_stop_marked():
        raise AuthorizationWaitSuspended(
            "host stop suspended the authorization wait before its decision was applied"
        )
    denied = tuple(
        answer
        for answer in answered.values()
        if answer.decision is ApprovalDecision.DENY
    )
    if denied:
        if any(answer.termination is ApprovalTermination.CANCEL for answer in denied):
            raise PermissionCancelledError(
                requirements,
                disclosure=disclosure,
                refusal="The operator cancelled this authorization request.",
            )
        kind_entries = tuple(entry for answer in denied for entry in answer.entries)
        refusal = (
            boundary_refusal(kind_entries[0].kind, denied_by="deny")
            if kind_entries
            else _domain_denial_sentence(requirements)
        )
        if comments := [answer.comment for answer in denied if answer.comment]:
            refusal = f"{refusal} The person said: {' '.join(comments)}"
        raise PermissionDeniedError(
            requirements, disclosure=disclosure, refusal=refusal
        )
    # Allow once admits this call and spends its cards; a task answer admits
    # the current goal within the scope the person chose. The caller resolves
    # its requirements again, which reads what Settings allow for good.
    note_allow_once(
        tuple(
            entry
            for answer in answered.values()
            if answer.decision is ApprovalDecision.APPROVE
            for entry in answer.entries
        ),
        spent=tuple(
            str(message_id)
            for message_id, answer in answered.items()
            if answer.decision is ApprovalDecision.APPROVE
        ),
    )
    note_workspace_grants(
        tuple(
            entry
            for answer in answered.values()
            if answer.decision is ApprovalDecision.TASK
            for entry in answer.entries
        )
    )


def _domain_denial_sentence(requirements: tuple[PermissionRequirement, ...]) -> str:
    named = "; ".join(
        f"{permission_level_label(item.level)} of {permission_object_label(item.object)}"
        for item in requirements
    )
    if not named:
        return "The operator denied this request."
    return f"The operator denied {named}."
