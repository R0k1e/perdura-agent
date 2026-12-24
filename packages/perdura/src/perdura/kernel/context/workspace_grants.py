"""Workspace grants: the sandbox leavings a person allowed one Context.

A grant answered on a card is either once, for one Operation, or for the
workspace. A workspace grant is durable state of the Context that asked: one
`context.workspace_granted` fact records it, the Context's snapshot holds it,
and it survives Host restarts. It ends when the authorization epoch advances
or the Context closes. A child Agent starts with its parent's workspace grants
as they stand at its creation; a grant made later stays on the Context that
received it.
"""

from __future__ import annotations

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    MessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.interaction_protocol import ApprovalDecision
from perdura.abi.plugin.permission import (
    ObjectPermissionRule,
    PermissionRuleLifetime,
)
from perdura.kernel.communication.queries import approval_answer
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.models import INITIAL_PERMISSION_GOAL_EPOCH
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_intent_digest,
    derive_message_id,
)
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field

GRANT_WORKSPACE = CommandName("context.grant_workspace")
CONTEXT_WORKSPACE_GRANTED = parse_message_name("context.workspace_granted")


class ContextWorkspaceGranted(BaseModel):
    """A person allowed these leavings for this Context's workspace.

    ``goal_epoch`` is the authorization epoch the answered card belongs to; a
    grant of an older epoch is refused.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    goal_epoch: int = Field(ge=0)
    entries: tuple[AlwaysAllowEntry, ...] = Field(min_length=1)
    # The approval card the person answered.
    request_message_id: MessageId


class GrantWorkspace(ContextWorkspaceGranted):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


def _state(value: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        value, model_type=ContextState, location="context.workspace_grants.state"
    )


def apply_workspace_grant(
    state: ContextState, payload: ContextWorkspaceGranted
) -> ContextState:
    record = state.record
    if payload.context_id != record.context_id:
        raise ContextCommandRefused("Workspace grant targets another Context")
    if record.lifecycle is not ContextLifecycle.OPEN:
        raise ContextCommandRefused("Workspace grant Context is not open")
    if payload.goal_epoch != record.permission_goal_epoch:
        raise ContextCommandRefused("Approval belongs to an expired task goal")
    granted = tuple(dict.fromkeys((*state.workspace_grants, *payload.entries)))
    if granted == state.workspace_grants:
        return state
    return state.model_copy(update={"workspace_grants": granted})


def workspace_grant_fact(
    *,
    state: ContextState,
    entries: tuple[AlwaysAllowEntry, ...],
    goal_epoch: int,
    request_message_id: MessageId,
    response_message_id: MessageId,
    occurred_at: OccurredAt,
    source: MessageSource,
) -> tuple[Message, ...]:
    """The fact a workspace answer on a card records, or none if it adds nothing.

    Its identity derives from the answer's own Message, so a retried answer
    names the same fact.
    """

    payload = ContextWorkspaceGranted(
        context_id=state.record.context_id,
        goal_epoch=goal_epoch,
        entries=entries,
        request_message_id=request_message_id,
    )
    if apply_workspace_grant(state, payload) is state:
        return ()
    return (
        Message(
            meta=MessageMeta(
                id=derive_message_id(
                    derive_downstream_command_id(response_message_id, GRANT_WORKSPACE),
                    0,
                ),
                name=CONTEXT_WORKSPACE_GRANTED,
                at=occurred_at,
                source=source,
                caused_by=response_message_id,
            ),
            data=payload,
        ),
    )


def _was_allowed_once(state: ContextState, rule: ObjectPermissionRule) -> bool:
    card = rule.approval_message_id
    answer = None if card is None else approval_answer(state.communication, card)
    return answer is not None and answer.decision is ApprovalDecision.APPROVE


def inherited_workspace_grants(
    parent: ContextState, child_context_id: ContextId
) -> tuple[tuple[AlwaysAllowEntry, ...], tuple[ObjectPermissionRule, ...]]:
    """The workspace grants a child Agent starts with: its parent's, as they stand.

    The sandbox leavings are copied as they are. A workspace-lifetime object
    rule of the parent's current epoch is copied as the child's own rule of
    its first epoch. Continuing rules are not copied: they reach the child
    through its lineage. Nor is a rule that Allow once left, which Steps and
    older records of code still hold: that answer was for one call.
    """

    record = parent.record
    rules = tuple(
        rule.model_copy(
            update={
                "id": derive_intent_digest(
                    "inherited-workspace-grant", rule.id, str(child_context_id)
                ),
                "owner_context_id": child_context_id,
                "goal_epoch": INITIAL_PERMISSION_GOAL_EPOCH,
            }
        )
        for rule in record.declarations.permissions.rules
        if rule.lifetime is PermissionRuleLifetime.TASK
        and rule.owner_context_id == record.context_id
        and rule.goal_epoch == record.permission_goal_epoch
        and not _was_allowed_once(parent, rule)
    )
    return parent.workspace_grants, rules


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    value = require_closed_frozen_model_instance(
        data, model_type=GrantWorkspace, location=str(GRANT_WORKSPACE)
    )
    payload = ContextWorkspaceGranted.model_validate(
        {key: getattr(value, key) for key in ContextWorkspaceGranted.model_fields}
    )
    current = _state(state)
    if apply_workspace_grant(current, payload) is current:
        return ()
    return (
        Message(
            meta=MessageMeta(
                id=value.message_id,
                name=CONTEXT_WORKSPACE_GRANTED,
                at=value.occurred_at,
                source=value.source,
            ),
            data=payload,
        ),
    )


def workspace_grant_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=GRANT_WORKSPACE,
            actor_scope=ActorScope.CONTEXT,
            input_model=GrantWorkspace,
            fingerprint_projector=default_fingerprint_projector(GrantWorkspace),
            authorizer=lambda data, state: isinstance(data, GrantWorkspace)
            and data.context_id == _state(state).record.context_id,
            decision=_decide,
            emitted_message_names=(CONTEXT_WORKSPACE_GRANTED,),
        ),
    )


def workspace_grant_message_definitions() -> tuple[MessageDefinition, ...]:
    def reduce(state: BaseModel, message: Message) -> BaseModel:
        if message.meta.name != CONTEXT_WORKSPACE_GRANTED:
            raise ValueError("Workspace grant reducer received another fact")
        payload = require_closed_frozen_model_instance(
            message.data,
            model_type=ContextWorkspaceGranted,
            location=str(CONTEXT_WORKSPACE_GRANTED),
        )
        return apply_workspace_grant(_state(state), payload)

    return (
        MessageDefinition(
            name=CONTEXT_WORKSPACE_GRANTED,
            scope=MessageScope.CONTEXT,
            payload=ContextWorkspaceGranted,
            schema_version=SchemaVersion(1),
            reducer=reduce,
        ),
    )
