"""Operator edits of the rule an approval card actually shows as blocking.

The requesting Context is not always the writer. An ancestor or blanket
revocation is changed on the Context that stores it, with that Context's
revision, and the card must already have named the broader effect.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.syscall import CodeRunOperationOrigin, OperationPhase
from perdura.abi.notice.message import (
    EndpointMessageSource,
    MessageSource,
    MessageSourceKind,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalRuleChange,
)
from perdura.abi.plugin.permission import (
    AuthorizationBlock,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.contracts.public.interaction.responses import AuthorizationGrantChoice
from perdura.kernel.communication.interaction_commands import (
    require_current_approval_source,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
)
from perdura.kernel.communication.queries import interaction_response_for, message_by_id
from perdura.kernel.context.authorization import replace_rules
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.permission_match import object_covers
from perdura.kernel.context.security_commands import (
    ChangeContextPermissions,
    ContextPermissionsChanged,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_intent_digest,
    derive_message_id,
    stored_message_id,
)
from perdura.kernel.messaging.message_log import CommandCommitReceipt, PositionedMessage
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SubscriptionId,
)

CHANGE_CONTEXT_PERMISSIONS = CommandName("context.change_permissions")


class AuthorizationReviewConflict(ContextCommandRefused):
    """The shown rule needs a fresh decision before this writer can apply it."""


async def recorded_ancestor_digest(
    receipt: CommandCommitReceipt | None,
    *,
    command_id: CommandId,
    writer_id: ContextId,
    get_message: Callable[[MessageId], Awaitable[PositionedMessage | None]],
) -> str | None:
    """The digest of this command's canonical permission fact, or nothing.

    A missing receipt or a fact that is not this writer's permission change is
    not evidence that the edit was applied. The caller must not skip the write.
    """

    if receipt is None:
        return None
    stored_id = stored_message_id(command_id, receipt.receipt.message_ids)
    if stored_id is None:
        return None
    message_id = stored_id
    positioned = await get_message(message_id)
    if positioned is None:
        return None
    message = positioned[2]
    data = message.data
    if (
        message.meta.id != message_id
        or not isinstance(data, ContextPermissionsChanged)
        or data.context_id != writer_id
    ):
        return None
    return data.edit_intent_digest


async def plan_ancestor_reviews(
    *,
    requesting: ContextState,
    request: ApprovalRequest,
    response: ApprovalResponse,
    sender_endpoint_id: EndpointId,
    request_message_id: MessageId,
    response_message_id: MessageId,
    occurred_at: OccurredAt,
    snapshot: Callable[[ContextId], Awaitable[ContextState]],
    run_id: RunId | None,
    subscription_id: SubscriptionId | None,
    applied_digest: Callable[[ContextId, CommandId], Awaitable[str | None]],
) -> tuple[tuple[ContextId, Command], ...]:
    """Build ancestor edits without submitting them.

    The caller submits the requesting Context's answer first. A writer is
    omitted only when this request's canonical receipt already records the
    edit. A stale or mismatched rule refuses here, before either write.
    """

    if response.decision is ApprovalDecision.DENY or not response.rule_changes:
        return ()
    writers = dict.fromkeys(
        change.writer_context_id
        for change in response.rule_changes
        if change.writer_context_id != requesting.record.context_id
    )
    if not writers:
        return ()
    source = EndpointMessageSource(
        kind=MessageSourceKind.ENDPOINT, endpoint_id=sender_endpoint_id
    )
    planned: list[tuple[ContextId, Command]] = []
    for writer_id in writers:
        command_id = authorization_edit_command_id(response_message_id, writer_id)
        command = reviewed_permission_command(
            writer=await snapshot(writer_id),
            blocks=request.blocks,
            changes=response.rule_changes,
            command_id=command_id,
            message_id=derive_message_id(command_id, 0),
            occurred_at=occurred_at,
            source=source,
            request_message_id=request_message_id,
            applied_digest=await applied_digest(writer_id, command_id),
        )
        if command is not None:
            planned.append((writer_id, command))
    if planned:
        if subscription_id is not None:
            raise ContextCommandRefused(
                "A subscription's approval does not change ancestor rules"
            )
        require_current_approval_source(
            requesting, run_id, request_message_id=request_message_id
        )
    return tuple(planned)


def authorization_edit_command_id(
    response_message_id: MessageId, writer_context_id: ContextId
) -> CommandId:
    """One writer edit belonging to the immutable operator decision."""

    return derive_downstream_command_id(
        response_message_id,
        CommandName(f"authorization.apply_permissions:{writer_context_id}"),
    )


async def complete_recorded_ancestor_reviews(
    *,
    state: ContextState,
    operation_id: OperationId,
    snapshot: Callable[[ContextId], Awaitable[ContextState]],
    read_receipt: Callable[
        [ContextId, CommandId], Awaitable[CommandCommitReceipt | None]
    ],
    get_message: Callable[[ContextId, MessageId], Awaitable[PositionedMessage | None]],
    submit: Callable[[ContextId, Command], Awaitable[object]],
    occurred_at: OccurredAt,
) -> None:
    """Finish this operation's committed operator decision after an interruption.

    Work is derived only from the operation's canonical card linkage and its
    immutable positive answer. It is not a new queue and cannot turn an
    unrelated historical approval into authority. The caller holds admission;
    each writer uses the same decision-derived command and receipt as HTTP/IM.
    No business effect is invoked here.
    """

    operation = state.operations.require(operation_id)
    authorization = operation.authorization
    if authorization is None:
        return
    if (
        operation.context_id != state.record.context_id
        or (
            operation.run_id is None
            and not isinstance(operation.origin, CodeRunOperationOrigin)
        )
        or operation.phase
        not in {
            OperationPhase.REQUEST_COMMITTED,
            OperationPhase.EXECUTING,
        }
        or state.record.lifecycle is not ContextLifecycle.OPEN
        or authorization.goal_epoch != state.record.permission_goal_epoch
    ):
        raise ContextCommandRefused("Recorded authorization no longer has its source")
    for request_id in authorization.request_message_ids:
        posted = message_by_id(state.communication, request_id)
        if (
            posted is None
            or not isinstance(posted.content, InteractionRequestContent)
            or not isinstance(posted.content.request, ApprovalRequest)
            or not posted.content.request.waits_for_decision
            or posted.content.context_id != state.record.context_id
            or posted.content.request.goal_epoch != authorization.goal_epoch
        ):
            raise ContextCommandRefused("Recorded authorization card is unavailable")
        answered = interaction_response_for(state.communication, request_id)
        if answered is None or not isinstance(
            answered.content, InteractionResponseContent
        ):
            continue
        response = answered.content.response
        if (
            not isinstance(response, ApprovalResponse)
            or response.decision is ApprovalDecision.DENY
            or not response.rule_changes
        ):
            continue

        async def applied_digest(
            writer_id: ContextId, command_id: CommandId
        ) -> str | None:
            return await recorded_ancestor_digest(
                await read_receipt(writer_id, command_id),
                command_id=command_id,
                writer_id=writer_id,
                get_message=lambda message_id: get_message(writer_id, message_id),
            )

        try:
            planned = await plan_ancestor_reviews(
                requesting=state,
                request=posted.content.request,
                response=response,
                sender_endpoint_id=answered.sender_endpoint_id,
                request_message_id=request_id,
                response_message_id=answered.message_id,
                occurred_at=occurred_at,
                snapshot=snapshot,
                run_id=operation.run_id,
                subscription_id=posted.content.subscription_id,
                applied_digest=applied_digest,
            )
        except AuthorizationReviewConflict:
            # The original intent cannot overwrite a changed writer. Let the
            # ordinary current permission check mint its exact new card.
            return
        for writer_id, command in planned:
            await submit(writer_id, command)


def reviewed_permission_command(
    *,
    writer: ContextState,
    blocks: tuple[AuthorizationBlock, ...],
    changes: tuple[ApprovalRuleChange, ...],
    command_id: CommandId,
    message_id: MessageId,
    occurred_at: OccurredAt,
    source: MessageSource,
    request_message_id: MessageId,
    applied_digest: str | None = None,
) -> Command | None:
    """The writer's full rule list after this card's edit, or nothing to change.

    A retry is already applied only when this request's canonical permission
    receipt carries that decision's exact digest. Current permission is checked
    separately, so a later revocation cannot cause this decision to be replayed.
    A first application still refuses a stale revision or a different object.
    """

    selected = tuple(
        change
        for change in changes
        if change.writer_context_id == writer.record.context_id
    )
    if not selected:
        return None
    expected_digest = derive_intent_digest(
        "approved-object-grant",
        str(request_message_id),
        *(change.model_dump_json() for change in selected),
    )
    existing = writer.record.declarations.permissions.rules
    if applied_digest is not None:
        if applied_digest != expected_digest:
            raise ContextCommandRefused(
                "Authorization receipt belongs to another decision"
            )
        # The decision was applied once. A later revocation is current authority,
        # not a reason to replay that old decision over it.
        return None
    try:
        replaced = replace_rules(
            existing,
            selected,
            writer_context_id=writer.record.context_id,
            writer_revision=writer.record.revision,
            goal_epoch=writer.record.permission_goal_epoch,
            blocks=blocks,
        )
    except ValueError as error:
        raise AuthorizationReviewConflict(str(error)) from error
    return Command(
        command_id=command_id,
        name=CHANGE_CONTEXT_PERMISSIONS,
        data=ChangeContextPermissions(
            edit_intent_digest=expected_digest,
            context_id=writer.record.context_id,
            expected_revision=writer.record.revision,
            permissions=PermissionConfiguration(rules=replaced),
            message_id=message_id,
            occurred_at=occurred_at,
            source=source,
        ),
    )


def reconsidered_grant_id(
    request_message_id: MessageId, grant: AuthorizationGrantChoice
) -> str:
    return derive_intent_digest(
        "reconsidered-object-grant",
        str(request_message_id),
        grant.object.model_dump_json(),
        grant.lifetime.value,
    )


def reconsidered_grant_command(
    *,
    writer: ContextState,
    grant: AuthorizationGrantChoice,
    command_id: CommandId,
    message_id: MessageId,
    occurred_at: OccurredAt,
    source: MessageSource,
    request_message_id: MessageId,
) -> Command | None:
    """Append one exact operator grant on the requesting Context.

    A reused identity that names another object refuses. An exact matching
    rule is already applied. A stored NONE is not replaced here.
    """

    if grant.level is PermissionLevel.NONE:
        raise ContextCommandRefused("A reconsideration grant must be positive")
    if grant.expected_revision != writer.record.revision:
        raise ContextCommandRefused("Permission rule revision is stale")
    existing = writer.record.declarations.permissions.rules
    if any(
        object_covers(rule.object, grant.object) and rule.level is PermissionLevel.NONE
        for rule in existing
    ):
        raise ContextCommandRefused("A grant cannot override an explicit revocation")
    rule_id = reconsidered_grant_id(request_message_id, grant)
    current = next((rule for rule in existing if rule.id == rule_id), None)
    epoch = (
        writer.record.permission_goal_epoch
        if grant.lifetime is PermissionRuleLifetime.TASK
        else None
    )
    if current is not None:
        if (
            current.object != grant.object
            or current.level != grant.level
            or current.lifetime != grant.lifetime
            or current.goal_epoch != epoch
            or current.provenance is not PermissionRuleProvenance.OPERATOR_EDIT
        ):
            raise ContextCommandRefused(
                "Permission review target no longer matches this card"
            )
        return None
    added = ObjectPermissionRule(
        id=rule_id,
        object=grant.object,
        level=grant.level,
        lifetime=grant.lifetime,
        owner_context_id=writer.record.context_id,
        goal_epoch=epoch,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        approval_message_id=None,
    )
    return Command(
        command_id=command_id,
        name=CHANGE_CONTEXT_PERMISSIONS,
        data=ChangeContextPermissions(
            edit_intent_digest=derive_intent_digest(
                "reconsidered-object-grant",
                str(request_message_id),
                rule_id,
            ),
            context_id=writer.record.context_id,
            expected_revision=writer.record.revision,
            permissions=PermissionConfiguration(rules=(*existing, added)),
            message_id=message_id,
            occurred_at=occurred_at,
            source=source,
        ),
    )
