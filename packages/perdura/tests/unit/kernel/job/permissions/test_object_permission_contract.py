"""Public object permission inputs refuse authority the caller cannot request."""

import pytest
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.primitive.identities import ContextId, InstanceId, MessageId
from pydantic import ValidationError


def _target() -> ContextPermissionObject:
    return ContextPermissionObject(
        instance_id=InstanceId("instance"), context_id=ContextId("workspace")
    )


def test_an_effect_cannot_request_a_prohibition() -> None:
    with pytest.raises(ValidationError):
        PermissionRequirement(object=_target(), level=PermissionLevel.NONE)


@pytest.mark.parametrize(
    ("spelling", "canonical"),
    (("BÜCHER.Example.", "xn--bcher-kva.example"), ("2001:0DB8::1", "2001:db8::1")),
)
def test_network_objects_normalize_destination_spelling(
    spelling: str, canonical: str
) -> None:
    target = NetworkEndpointPermissionObject(
        instance_id=InstanceId("instance"),
        namespace=NetworkNamespace.HOST,
        host=spelling,
        port=443,
    )
    assert target.host == canonical
    assert target != target.model_copy(update={"namespace": NetworkNamespace.TASK})


def test_a_task_rule_requires_its_goal_identity() -> None:
    with pytest.raises(ValidationError):
        ObjectPermissionRule(
            id="rule",
            object=_target(),
            level=PermissionLevel.READ,
            lifetime=PermissionRuleLifetime.TASK,
            owner_context_id=ContextId("workspace"),
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        )


def test_approving_a_request_cannot_create_an_explicit_none_rule() -> None:
    with pytest.raises(ValidationError):
        ObjectPermissionRule(
            id="rule",
            object=_target(),
            level=PermissionLevel.NONE,
            lifetime=PermissionRuleLifetime.CONTINUING,
            owner_context_id=ContextId("workspace"),
            provenance=PermissionRuleProvenance.APPROVED_REQUEST,
            approval_message_id=MessageId("request"),
        )


def test_a_counterpart_cannot_substitute_an_account_from_another_instance() -> None:
    account = MessagingAccountPermissionObject(
        instance_id=InstanceId("first"),
        owner=IMProfileOwner(scope=OwnerScopeKind.CONTEXT, owner_id="workspace"),
        platform="email",
        profile_name="procurement",
        account_identity="buyer@example.test",
        service_identity="mail.example.test",
    )
    with pytest.raises(ValidationError):
        MessagingCounterpartPermissionObject(
            instance_id=InstanceId("second"),
            account=account,
            counterpart_kind=MessagingCounterpartKind.EMAIL,
            counterpart_id="supplier@example.test",
        )
