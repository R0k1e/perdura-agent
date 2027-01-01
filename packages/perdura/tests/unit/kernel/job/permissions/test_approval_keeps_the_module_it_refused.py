"""An answer to a card keeps the refused object and its actual owner."""

import pytest
from helpers.row_approvals import resolve_approval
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
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID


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
async def test_native_approval_records_the_answer_without_granting_an_endpoint(
    tmp_path, decision: ApprovalDecision
) -> None:
    refused = _request()
    result = await resolve_approval(tmp_path, decision, (refused,))
    record = result.record
    same = refused.requirements[0]
    elsewhere = _request("other.example.com").requirements[0]
    requirements = (same, elsewhere)
    assert record.declarations.permissions == result.before.declarations.permissions
    assert record.revision == result.before.revision
    assert "context.permissions_changed" not in result.fact_names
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
        message for message in result.messages if message.reply_to == "approval-request"
    ]
    assert len(responses) == 1
    assert isinstance(responses[0].content, InteractionResponseContent)
    assert isinstance(responses[0].content.response, ApprovalResponse)
    assert responses[0].content.response.decision is decision
    assert result.untouched == result.untouched_before


async def test_a_denial_creates_no_authority(tmp_path) -> None:
    result = await resolve_approval(tmp_path, ApprovalDecision.DENY, (_request(),))
    assert result.record == result.before
    assert result.untouched == result.untouched_before
    responses = [
        message for message in result.messages if message.reply_to == "approval-request"
    ]
    assert len(responses) == 1
    assert isinstance(responses[0].content, InteractionResponseContent)
    assert isinstance(responses[0].content.response, ApprovalResponse)
    assert responses[0].content.response.decision is ApprovalDecision.DENY
    assert responses[0].message_id == "approval-response"
    assert "context.permissions_changed" not in result.fact_names


async def test_one_batch_decision_does_not_grant_every_approved_endpoint(
    tmp_path,
) -> None:
    requests = (_request(), _request("archive.example.com"))
    result = await resolve_approval(tmp_path, ApprovalDecision.ALWAYS, requests)
    assert "context.permissions_changed" not in result.fact_names
    requirements = tuple(item.requirements[0] for item in requests)
    record = result.record
    assert record.declarations.permissions == result.before.declarations.permissions
    assert record.revision == result.before.revision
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
    assert result.untouched == result.untouched_before
