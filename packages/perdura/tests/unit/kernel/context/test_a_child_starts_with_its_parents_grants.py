"""A child Agent gets the workspace grants of its parent's current goal."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, open_context_store
from helpers.conversation_rows import AGENT, CONVERSATION_ROWS, PERSON, post
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    RuntimeResourcePermissionObject,
)
from perdura.kernel.communication.models import (
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.context.current_state_records import ContextWorkspaceGrants
from perdura.kernel.context.inherited_grants import grants_for_child
from perdura.kernel.context.models import INITIAL_PERMISSION_GOAL_EPOCH
from perdura.primitive.identities import ContextId, MessageId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]

_CHILD = ContextId("child")
_FOLDER = AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target="/srv/data")


def _rule(name: str, **fields: object) -> ObjectPermissionRule:
    return ObjectPermissionRule.model_validate(
        {
            "id": name,
            "object": RuntimeResourcePermissionObject(
                instance_id="instance",
                context_id=CONTEXT,
                resource_kind="report",
                resource_identity=name,
            ),
            "level": PermissionLevel.READ,
            "lifetime": PermissionRuleLifetime.TASK,
            "provenance": PermissionRuleProvenance.OPERATOR_EDIT
            if "approval_message_id" not in fields
            else PermissionRuleProvenance.APPROVED_REQUEST,
            "owner_context_id": CONTEXT,
            "goal_epoch": 2,
            **fields,
        }
    )


async def test_only_current_workspace_rules_are_copied(tmp_path: Path) -> None:
    allowed_once = post(
        "answer",
        sender=PERSON,
        reply_to="card",
        content=InteractionResponseContent(
            kind=MessageContentKind.INTERACTION_RESPONSE,
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.APPROVE
            ),
        ),
    )
    store = await open_context_store(
        tmp_path / "domain.db",
        *CONVERSATION_ROWS,
        ContextWorkspaceGrants(entries=(_FOLDER,)),
        PostedCommunicationMessage.model_validate(
            allowed_once.model_dump(
                include=set(PostedCommunicationMessage.model_fields)
            )
        ),
        _rule("kept"),
        _rule("earlier", goal_epoch=1),
        _rule(
            "continuing", lifetime=PermissionRuleLifetime.CONTINUING, goal_epoch=None
        ),
        _rule("once", approval_message_id=MessageId("card")),
        _rule("unanswered", approval_message_id=MessageId("another")),
    )
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(
                update={
                    "permission_goal_epoch": 2,
                    "responsible_endpoint_id": AGENT,
                }
            )
        )
    )
    entries, rules = await store.read(lambda rows: grants_for_child(rows, _CHILD))
    assert entries == (_FOLDER,)
    assert [rule.object.resource_identity for rule in rules] == [
        "kept",
        "unanswered",
    ]
    assert {rule.owner_context_id for rule in rules} == {_CHILD}
    assert {rule.goal_epoch for rule in rules} == {INITIAL_PERMISSION_GOAL_EPOCH}
    again = await store.read(lambda rows: grants_for_child(rows, _CHILD))
    other = await store.read(lambda rows: grants_for_child(rows, ContextId("other")))
    assert again == (entries, rules)
    assert {rule.id for rule in other[1]}.isdisjoint({rule.id for rule in rules})
    await store.log.close()


async def test_a_context_without_grants_hands_none_on(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    assert await store.read(lambda rows: grants_for_child(rows, _CHILD)) == ((), ())
    await store.log.close()
