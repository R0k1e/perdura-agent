"""Native approval reducers preserve the refused object and its actual owner."""

import pytest
from helpers.declared_waker_fixtures import OTHER_RUN_ID, RUN_ID
from helpers.native_approval_contracts import resolve_native_approval
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.plugin.interaction_protocol import ApprovalDecision, ApprovalResponse
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.kernel.communication.models import InteractionResponseContent
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.security_commands import ContextPermissionsChanged
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.legacy.runs import run_by_id


def _request(host: str = "api.example.com") -> PermissionRequest:
    return PermissionRequest(
        requirements=(
            PermissionRequirement(
                object=NetworkEndpointPermissionObject(
                    instance_id=LOCAL_INSTANCE_ID,
                    namespace=NetworkNamespace.TASK,
                    host=host,
                    port=443,
                ),
                level=PermissionLevel.READ_WRITE,
            ),
        ),
        reason="Send the release notice",
    )


def _resolved(record, requirements, **lineage):
    return resolve_context_permissions(
        ContextLineage(nodes=(record,), **lineage),
        requirements,
        goal_epoch=record.permission_goal_epoch,
    )


@pytest.mark.parametrize(
    "decision",
    [ApprovalDecision.APPROVE, ApprovalDecision.ALWAYS],
)
def test_native_approval_records_the_answer_without_granting_an_endpoint(
    decision: ApprovalDecision,
) -> None:
    refused = _request()
    result = resolve_native_approval(decision, (refused,))
    record = result.after.record
    same = refused.requirements[0]
    elsewhere = _request("other.example.com").requirements[0]
    requirements = (same, elsewhere)
    assert (
        record.declarations.permissions == result.before.record.declarations.permissions
    )
    assert record.revision == result.before.record.revision
    assert not any(
        isinstance(fact.data, ContextPermissionsChanged) for fact in result.facts
    )
    opened = _resolved(record, requirements, network=True)
    assert opened.allowed == requirements
    assert opened.missing == opened.denied == ()
    closed = _resolved(
        record, requirements, network=False, approval=ApprovalPolicy.NEVER
    )
    assert closed.denied == requirements
    assert closed.missing == closed.asks == ()
    granted = _resolved(
        record,
        requirements,
        network=False,
        approval=ApprovalPolicy.NEVER,
        always_allow=(
            AlwaysAllowEntry(kind=EscalationKind.NETWORK, target="api.example.com:443"),
        ),
    )
    assert granted.allowed == (same,)
    assert granted.denied == (elsewhere,)
    responses = [
        message
        for message in result.after.communication.all_messages()
        if message.reply_to == "approval-request"
    ]
    assert len(responses) == 1
    assert isinstance(responses[0].content, InteractionResponseContent)
    assert isinstance(responses[0].content.response, ApprovalResponse)
    assert responses[0].content.response.decision is decision
    assert run_by_id(result.after, RUN_ID) == run_by_id(result.before, RUN_ID)
    assert run_by_id(result.after, OTHER_RUN_ID) == run_by_id(
        result.before, OTHER_RUN_ID
    )
    assert result.after.resources == result.before.resources


def test_a_denial_creates_no_authority() -> None:
    result = resolve_native_approval(ApprovalDecision.DENY, (_request(),))
    assert result.after.record == result.before.record
    assert result.after.runs == result.before.runs
    assert result.after.resources == result.before.resources
    responses = [
        message
        for message in result.after.communication.all_messages()
        if message.reply_to == "approval-request"
    ]
    assert len(responses) == 1
    assert isinstance(responses[0].content, InteractionResponseContent)
    assert isinstance(responses[0].content.response, ApprovalResponse)
    assert responses[0].content.response.decision is ApprovalDecision.DENY
    assert responses[0].message_id == "approval-response"
    assert not any(
        isinstance(fact.data, ContextPermissionsChanged) for fact in result.facts
    )


def test_one_batch_decision_does_not_grant_every_approved_endpoint() -> None:
    requests = (_request(), _request("archive.example.com"))
    result = resolve_native_approval(ApprovalDecision.ALWAYS, requests)
    assert not any(
        isinstance(fact.data, ContextPermissionsChanged) for fact in result.facts
    )
    requirements = tuple(item.requirements[0] for item in requests)
    record = result.after.record
    assert (
        record.declarations.permissions == result.before.record.declarations.permissions
    )
    assert record.revision == result.before.record.revision
    opened = _resolved(record, requirements, network=True)
    assert opened.allowed == requirements
    assert opened.denied == opened.missing == ()
    closed = _resolved(
        record, requirements, network=False, approval=ApprovalPolicy.NEVER
    )
    assert closed.denied == requirements
    assert closed.asks == ()
    granted = _resolved(
        record,
        requirements,
        network=False,
        approval=ApprovalPolicy.NEVER,
        always_allow=(
            AlwaysAllowEntry(kind=EscalationKind.NETWORK, target="api.example.com:443"),
        ),
    )
    assert granted.allowed == (requirements[0],)
    assert granted.denied == (requirements[1],)
    assert result.after.runs == result.before.runs
    assert result.after.resources == result.before.resources
