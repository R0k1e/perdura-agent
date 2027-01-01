"""What the cards of a Context say now: who waits on one, and what it allows.

A card is a Message that asks a person. It has one answer, the first
interaction response to it. An approval belongs to the permission goal it was
asked in. Allow once admits the one call of code that waited on the card, so
the call and its cards are read together.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import NamedTuple

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, allow_covers
from perdura.abi.execution.syscall import CodeRunOperationOrigin, OperationPhase
from perdura.abi.plugin.events import SubscriptionId
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
)
from perdura.abi.plugin.permission import AuthorizationBlock, PermissionRequirement
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.authorization import is_domain_authorization
from perdura.kernel.context.events.subscription_reads import (
    firing_subscription,
    sound_subscription,
)
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.permission_match import (
    object_covers,
    rule_applies_to_context,
)
from perdura.kernel.context.permissions import level_covers
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    MESSAGE,
    OPERATION,
    PERMISSION_RULE,
    WORKSPACE_GRANTS,
    context_of,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import MessageId, OperationId


class ApprovalCard(NamedTuple):
    """One card that asks for an approval."""

    posted: PostedCommunicationMessage
    content: InteractionRequestContent
    request: ApprovalRequest

    @property
    def message_id(self) -> MessageId:
        return self.posted.message_id

    def asks_for(self, requirement: PermissionRequirement) -> bool:
        return any(
            requirement in permission.requirements
            for permission in self.request.permissions
        )


def approval_card(
    posted: PostedCommunicationMessage | None,
) -> ApprovalCard | None:
    if (
        posted is None
        or not isinstance(content := posted.content, InteractionRequestContent)
        or not isinstance(request := content.request, ApprovalRequest)
    ):
        return None
    return ApprovalCard(posted, content, request)


def cards_of_goal(rows: RowReader, goal_epoch: int) -> tuple[ApprovalCard, ...]:
    """The approvals asked in one goal, answered or not, in order."""

    return tuple(
        card
        for posted in rows.where(MESSAGE, "approval_goal", str(goal_epoch))
        if (card := approval_card(posted)) is not None
    )


def approval_answer(rows: RowReader, card_id: MessageId) -> ApprovalResponse | None:
    """What the person answered on one approval; None while it is open."""

    answer = response_to(rows, card_id)
    if (
        answer is None
        or not isinstance(answer.content, InteractionResponseContent)
        or not isinstance(answer.content.response, ApprovalResponse)
    ):
        return None
    return answer.content.response


def pending_card(
    rows: RowReader,
    requirement: PermissionRequirement,
    *,
    goal_epoch: int,
    subscription_id: SubscriptionId | None = None,
    blocks: tuple[AuthorizationBlock, ...] | None = None,
    waits_for_decision: bool | None = None,
    among: tuple[MessageId, ...] | None = None,
) -> ApprovalCard | None:
    """An open card that asks a person for this requirement in this goal.

    Code and each subscription raise their own cards. `blocks` and
    `waits_for_decision` select the card that can decide one admission, and
    `among` limits the search to the cards one call already waits on.
    """

    for card in cards_of_goal(rows, goal_epoch):
        if (
            (among is None or card.message_id in among)
            and card.content.subscription_id == subscription_id
            and card.content.run_id is None
            and card.asks_for(requirement)
            and (blocks is None or card.request.blocks == blocks)
            and waits_for_decision in {None, card.request.waits_for_decision}
            and response_to(rows, card.message_id) is None
            and approval_still_applies(
                rows, context_of(rows), card.content, card.message_id
            )
        ):
            return card
    return None


def denied_card(
    rows: RowReader,
    requirement: PermissionRequirement,
    *,
    goal_epoch: int,
    stands: Callable[[PostedCommunicationMessage], bool],
    subscription_id: SubscriptionId | None = None,
) -> ApprovalCard | None:
    """The latest refusal of exactly this object and level by code's card.

    `stands` tells whether a refused card still answers for its work; one that
    does not leaves the same thing to be asked again.
    """

    for card in reversed(cards_of_goal(rows, goal_epoch)):
        if (
            card.content.subscription_id == subscription_id
            and card.asks_for(requirement)
            and (answer := approval_answer(rows, card.message_id)) is not None
            and answer.decision is ApprovalDecision.DENY
            and stands(card.posted)
        ):
            return card
    return None


def cards_of_call(rows: RowReader, operation_id: OperationId) -> tuple[MessageId, ...]:
    """The cards one call waits on: those it noted, and those that name it.

    A call that has not entered its effect notes its cards in its own row. A
    call in flight is named by the card.
    """

    operation = rows.get(OPERATION, str(operation_id))
    if operation is None:
        return ()
    noted = (
        ()
        if operation.authorization is None
        else operation.authorization.request_message_ids
    )
    naming = (
        posted.message_id
        for posted in rows.where(MESSAGE, "waiting_call", str(operation_id))
    )
    return tuple(dict.fromkeys((*noted, *naming)))


def calls_waiting_on(
    rows: RowReader, card_id: MessageId
) -> tuple[NativeOperationRecord, ...]:
    """Every call that waits or waited on one card, ended ones included.

    Code posts its own cards. Firings of one subscription can share a card
    across CodeRuns, so its goal finds the calls that noted it. A call of later
    code may use an answered card up: ``unspent_approval``.
    """

    posted = rows.get(MESSAGE, str(card_id))
    if posted is None or not isinstance(
        content := posted.content, InteractionRequestContent
    ):
        return ()
    record = (
        None
        if posted.code_run_id is None
        else rows.get(CODE_RUN_RECORD, str(posted.code_run_id))
    )
    if content.subscription_id is not None and isinstance(
        content.request, ApprovalRequest
    ):
        noted = rows.where(OPERATION, "noted_cards_in", str(content.request.goal_epoch))
    elif record is None or record.claim_id is None:
        noted = rows.where(OPERATION, *OPERATION.unfinished)
    else:
        noted = rows.where(OPERATION, "claim", str(record.claim_id))
    named = (
        None
        if content.in_flight_operation_id is None
        else rows.get(OPERATION, str(content.in_flight_operation_id))
    )
    calls = {
        call.operation_id: call
        for call in noted
        if call.authorization is not None
        and card_id in call.authorization.request_message_ids
    }
    if named is not None:
        calls[named.operation_id] = named
    return tuple(calls.values())


def code_waits_on_card(rows: RowReader, card_id: MessageId) -> bool:
    """Whether a call of code asked this card: its Allow once is that call's."""

    return any(
        isinstance(operation.origin, CodeRunOperationOrigin)
        for operation in calls_waiting_on(rows, card_id)
    )


def authorizing_cards(
    rows: RowReader, operation_id: OperationId
) -> tuple[ApprovalCard, ...]:
    """One call's own cards and the answers held by its active subscription."""
    operation = rows.get(OPERATION, str(operation_id))
    if operation is None:
        return ()
    cards = tuple(
        card
        for identity in cards_of_call(rows, operation_id)
        if (card := approval_card(rows.get(MESSAGE, str(identity)))) is not None
    )
    if not isinstance(operation.origin, CodeRunOperationOrigin):
        return cards
    subscription = firing_subscription(rows, operation.origin.claim_message_id)
    if subscription is None:
        return cards
    return cards + tuple(
        card
        for card in cards_of_goal(rows, context_of(rows).permission_goal_epoch)
        if card.content.subscription_id == subscription.subscription_id
    )


def allowed_once_for_call(
    rows: RowReader, operation_id: OperationId
) -> tuple[AlwaysAllowEntry, ...]:
    """The leavings the call and its traffic may use."""
    return tuple(
        dict.fromkeys(
            entry
            for card in authorizing_cards(rows, operation_id)
            if (answer := approval_answer(rows, card.message_id)) is not None
            and answer.decision is ApprovalDecision.APPROVE
            for entry in card.request.sandbox_entries_for(answer)
        )
    )


def unspent_approval(
    rows: RowReader, context: ContextMetadata, requirement: PermissionRequirement
) -> MessageId | None:
    """The card code asked itself, allowed once, that no call has used yet.

    The call that uses it may be of later code than the one that asked.
    """

    goal = context.permission_goal_epoch
    for card in cards_of_goal(rows, goal):
        if (
            card.content.from_code
            and card.asks_for(requirement)
            and (answer := approval_answer(rows, card.message_id)) is not None
            and answer.decision is ApprovalDecision.APPROVE
            and not code_waits_on_card(rows, card.message_id)
            and not any(
                call.authorization is not None
                and card.message_id in call.authorization.request_message_ids
                for call in rows.where(OPERATION, "noted_cards_in", str(goal))
            )
        ):
            return card.message_id
    return None


def covered_by_a_standing_grant(
    rows: RowReader,
    context: ContextMetadata,
    card_id: MessageId,
    always_allow: tuple[AlwaysAllowEntry, ...],
) -> bool:
    """Whether the grants in force now allow all that this open card asks.

    ``always_allow`` is what Settings hold now. An earlier answer for good
    allows nothing by itself: its entry may have been removed since. An
    object a lasting answer allows is a rule by then.
    """

    asked = approval_card(rows.get(MESSAGE, str(card_id)))
    if asked is None or asked.content.run_id is not None or asked.request.blocks:
        return False
    held = rows.get(WORKSPACE_GRANTS, "singleton")
    workspace = (
        held.entries
        if held is not None
        and context.permission_goal_epoch == asked.request.goal_epoch
        else ()
    )
    rules = tuple(
        rule
        for rule in rows.all(PERMISSION_RULE)
        if rule_applies_to_context(
            rule, context.context_id, context.context_id, context.permission_goal_epoch
        )
    )
    covered = all(
        any(allow_covers(entry, item) for entry in (*workspace, *always_allow))
        for item in asked.request.always_allow
    )
    ruled = all(
        any(
            object_covers(rule.object, requirement.object)
            and level_covers(rule.level, requirement.level)
            for rule in rules
        )
        for permission in asked.request.permissions
        for requirement in permission.requirements
        if is_domain_authorization(requirement)
    )
    return covered and ruled


def approval_refusal(
    rows: RowReader,
    context: ContextMetadata,
    content: InteractionRequestContent,
    card_id: MessageId | None,
) -> str | None:
    """Why a positive answer to this approval is refused now, if it is.

    A pause refuses for as long as it lasts, except on the card of a subscription.
    """

    refusal = _lasting_refusal(rows, context, content, card_id)
    if refusal is None and context.paused and content.subscription_id is None:
        return "Approval belongs to a task that is no longer current"
    return refusal


def _lasting_refusal(
    rows: RowReader,
    context: ContextMetadata,
    content: InteractionRequestContent,
    card_id: MessageId | None,
) -> str | None:
    """What refuses a positive answer and no later event undoes.

    A card of code belongs to its Context and is current while that is open,
    whether or not the code still waits. One that calls wait on is current
    only until the last of them ended: allowing it later would grant what
    nobody asks for any more. A subscription's card also requires a live
    subscription. A card that still names a released Run asks for a task
    that had ended before the upgrade. The goal is checked against the request.
    """

    is_open = context.lifecycle is ContextLifecycle.OPEN
    if content.run_id is not None:
        return "Approval belongs to a task that is no longer current"
    if content.subscription_id is not None:
        subscription = sound_subscription(rows, content.subscription_id)
        if not is_open or subscription is None or subscription.cancelled:
            return "Approval belongs to a subscription that is no longer active"
        # A running command can report a refusal for later firings.
        if content.in_flight_operation_id is not None:
            return None
    if not is_open:
        return "Approval belongs to an Agent that is closed"
    calls = () if card_id is None else calls_waiting_on(rows, card_id)
    if any(isinstance(call.origin, CodeRunOperationOrigin) for call in calls) and all(
        call.phase is OperationPhase.SETTLED for call in calls
    ):
        return "The call that asked for this approval has ended"
    return None


def approval_still_applies(
    rows: RowReader,
    context: ContextMetadata,
    content: InteractionRequestContent,
    card_id: MessageId,
) -> bool:
    """Whether a waiting approval can still be allowed, ever.

    A request every positive answer would refuse is offered by no surface.
    """

    request = content.request
    if not isinstance(request, ApprovalRequest) or not request.waits_for_decision:
        return True
    return (
        request.goal_epoch == context.permission_goal_epoch
        and _lasting_refusal(rows, context, content, card_id) is None
    )


__all__ = [
    "ApprovalCard",
    "allowed_once_for_call",
    "approval_answer",
    "approval_card",
    "approval_refusal",
    "approval_still_applies",
    "authorizing_cards",
    "calls_waiting_on",
    "cards_of_call",
    "cards_of_goal",
    "code_waits_on_card",
    "covered_by_a_standing_grant",
    "denied_card",
    "pending_card",
    "unspent_approval",
]
