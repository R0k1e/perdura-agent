"""Operator review refuses a reused rule identity and a stale writer revision."""

import pytest
from perdura.abi.notice.message import EndpointMessageSource, MessageSourceKind
from perdura.abi.plugin.interaction_protocol import ApprovalRuleChange
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    AuthorizationBlock,
    MessagingAccountPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.authorization_review import (
    reconsidered_grant_command,
    reconsidered_grant_id,
    reviewed_permission_command,
)
from perdura.contracts.public.interaction.responses import AuthorizationGrantChoice
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.security_commands import ChangeContextPermissions
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    EndpointId,
    InstanceId,
    MessageId,
    OccurredAt,
)

_CONTEXT = ContextId("writer")
_INSTANCE = InstanceId("local")
_SOURCE = EndpointMessageSource(
    kind=MessageSourceKind.ENDPOINT, endpoint_id=EndpointId("context:writer")
)


def _account(profile: str = "main") -> MessagingAccountPermissionObject:
    return MessagingAccountPermissionObject(
        instance_id=_INSTANCE,
        owner=IMProfileOwner.context(_CONTEXT),
        platform="example",
        profile_name=profile,
        account_identity="acct",
        service_identity="https://example.test",
    )


def _rule(
    rule_id: str,
    account: MessagingAccountPermissionObject,
    level: PermissionLevel = PermissionLevel.NONE,
) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=rule_id,
        object=account,
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_CONTEXT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _block(rule: ObjectPermissionRule, *, revision: int = 0) -> AuthorizationBlock:
    return AuthorizationBlock(
        rule_id=rule.id,
        writer_context_id=_CONTEXT,
        writer_revision=revision,
        object=rule.object,
        level=rule.level,
        lifetime=rule.lifetime,
        broader=False,
        requesting_context_id=_CONTEXT,
    )


def _change(
    rule: ObjectPermissionRule,
    *,
    revision: int = 0,
    level: PermissionLevel = PermissionLevel.READ,
) -> ApprovalRuleChange:
    return ApprovalRuleChange(
        rule_id=rule.id,
        writer_context_id=_CONTEXT,
        expected_revision=revision,
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
    )


def _state(*rules: ObjectPermissionRule, revision: int = 0) -> ContextState:
    return ContextState(
        record=ContextRecord(
            context_id=_CONTEXT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Writer",
            instructions="",
            revision=revision,
            declarations=ContextDeclarations(
                permissions=PermissionConfiguration(rules=rules)
            ),
        )
    )


def _review(writer: ContextState, *changes: ApprovalRuleChange, blocks: tuple):
    return reviewed_permission_command(
        writer=writer,
        blocks=blocks,
        changes=changes,
        command_id=CommandId("review-command"),
        message_id=MessageId("review-message"),
        occurred_at=OccurredAt(1),
        source=_SOURCE,
        request_message_id=MessageId("card"),
    )


def test_a_reused_rule_id_with_a_different_object_is_not_this_cards_edit() -> None:
    shown = _account("main")
    moved = _account("other")
    live = _rule("rule-1", moved)
    card = _block(_rule("rule-1", shown))
    with pytest.raises(ContextCommandRefused, match="no longer matches"):
        _review(_state(live), _change(live), blocks=(card,))


def test_one_stale_block_refuses_the_whole_review() -> None:
    mailbox = _rule("mailbox", _account("mailbox"))
    channel = _rule("channel", _account("channel"))
    writer = _state(mailbox, channel, revision=3)
    with pytest.raises(ContextCommandRefused, match="stale"):
        _review(
            writer,
            _change(mailbox, revision=3),
            _change(channel, revision=2),
            blocks=(_block(mailbox, revision=3), _block(channel, revision=2)),
        )


def test_an_exact_retry_does_not_write_again() -> None:
    rule = _rule("rule-1", _account(), PermissionLevel.READ)
    command = reviewed_permission_command(
        writer=_state(rule),
        blocks=(_block(rule),),
        changes=(_change(rule),),
        command_id=CommandId("review-command"),
        message_id=MessageId("review-message"),
        occurred_at=OccurredAt(1),
        source=_SOURCE,
        request_message_id=MessageId("card"),
        applied_digest=derive_intent_digest(
            "approved-object-grant", "card", _change(rule).model_dump_json()
        ),
    )
    assert command is None


def test_a_shape_match_without_this_requests_receipt_is_not_applied() -> None:
    rule = _rule("rule-1", _account(), PermissionLevel.READ)
    command = _review(
        _state(rule),
        _change(rule),
        blocks=(_block(rule),),
    )
    assert command is not None


def test_a_reconsidered_grant_is_future_only_and_cannot_ignore_none() -> None:
    account = _account()
    grant = AuthorizationGrantChoice(
        object=account,
        level=PermissionLevel.READ,
        lifetime=PermissionRuleLifetime.TASK,
        expected_revision=0,
    )
    command = reconsidered_grant_command(
        writer=_state(),
        grant=grant,
        command_id=CommandId("grant-command"),
        message_id=MessageId("grant-message"),
        occurred_at=OccurredAt(2),
        source=_SOURCE,
        request_message_id=MessageId("card"),
    )
    assert command is not None
    recorded = ChangeContextPermissions.model_validate(command.data)
    assert recorded.expected_revision == 0
    stored = recorded.permissions.rules
    assert len(stored) == 1
    assert stored[0].object == account
    assert stored[0].level is PermissionLevel.READ
    assert stored[0].lifetime is PermissionRuleLifetime.TASK
    assert stored[0].provenance is PermissionRuleProvenance.OPERATOR_EDIT
    assert stored[0].id == reconsidered_grant_id(MessageId("card"), grant)

    blocked = _state(_rule("none", account))
    with pytest.raises(ContextCommandRefused, match="cannot override"):
        reconsidered_grant_command(
            writer=blocked,
            grant=grant,
            command_id=CommandId("grant-command"),
            message_id=MessageId("grant-message"),
            occurred_at=OccurredAt(2),
            source=_SOURCE,
            request_message_id=MessageId("card"),
        )
    stale = grant.model_copy(update={"expected_revision": 4})
    with pytest.raises(ContextCommandRefused, match="stale"):
        reconsidered_grant_command(
            writer=_state(),
            grant=stale,
            command_id=CommandId("grant-command"),
            message_id=MessageId("grant-message"),
            occurred_at=OccurredAt(2),
            source=_SOURCE,
            request_message_id=MessageId("card"),
        )
    planted = _rule(reconsidered_grant_id(MessageId("card"), grant), _account("other"))
    with pytest.raises(ContextCommandRefused, match="no longer matches"):
        reconsidered_grant_command(
            writer=_state(planted),
            grant=grant,
            command_id=CommandId("grant-command"),
            message_id=MessageId("grant-message"),
            occurred_at=OccurredAt(2),
            source=_SOURCE,
            request_message_id=MessageId("card"),
        )
