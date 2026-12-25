"""A leaving keeps its object, its card, and the syscall wire the Agent consumes.

A read inside the sandbox is not a refusal, and a stored NONE does not make
it one. Network that is off, and a write outside the writable roots, ask
when approval is on-request. When the policy is never, the same leaving is
refused without waiting, and one remediation card names the leaving for an
explicit operator action. The held admission check raises that result.
Structural shell failures still retain process output.
"""

from pathlib import Path

import pytest
from helpers.code_call_operations import open_code_call_context
from helpers.context_store import SOURCE
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import OperationPhase, SyscallErrorCategory
from perdura.abi.plugin.channel import InteractionRequestLifecycleState
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.plugin.permission_refusal import permission_refusal
from perdura.abi.plugin.shell_denial import (
    ShellBoundaryDenialDetails,
    shell_boundary_denial,
)
from perdura.app.card_lifecycle import card_lifecycle
from perdura.infra.runtime.effects.outcomes import (
    normalize_vfs_error,
)
from perdura.kernel.communication.pending_requests import unanswered_requests
from perdura.kernel.context.rows import CODE_RUN_CLAIM, MESSAGE, context_record
from perdura.kernel.context.security_commands import (
    CHANGE_CONTEXT_PERMISSIONS,
    ChangeContextPermissions,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import MessageId, OccurredAt

_OUTSIDE = "/srv/perdura-outside/notes.txt"


def _leaving(kind: str) -> PermissionRequirement:
    if kind == "file":
        return PermissionRequirement(
            object=FilesystemPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                namespace=FilesystemNamespace.HOST,
                owner_context_id=None,
                path=_OUTSIDE,
            ),
            level=PermissionLevel.READ_WRITE,
        )
    return PermissionRequirement(
        object=NetworkEndpointPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=NetworkNamespace.TASK,
            host="api.example.test",
            port=443,
        ),
        level=PermissionLevel.READ,
    )


@pytest.fixture
async def context(tmp_path: Path):
    opened = await open_code_call_context(tmp_path)
    try:
        yield opened
    finally:
        await opened.held.close()


async def _effect(context):
    """The executor of one call of running code that is executing."""

    call = await context.records_call("prepared.effect", phase=OperationPhase.EXECUTING)
    return call.operation_id, context.executor(call)


async def _messages(context):
    return await context.rows(lambda rows: rows.all(MESSAGE))


async def _require(context, executor, requirement, reason: str) -> None:
    # The admission lock is already held, so a leaving raises instead of waiting.
    async with context.coordinator.hold():
        await executor.require_permissions((requirement,), reason=reason)


@pytest.mark.parametrize("kind", ("file", "network"))
async def test_a_native_refusal_publishes_its_actual_object_and_retained_card(
    context, kind: str
):
    context.network = False
    requirement = _leaving(kind)
    operation_id, executor = await _effect(context)
    with pytest.raises(PermissionRequiredError) as captured:
        await _require(context, executor, requirement, "Use this exact prepared object")
    refused = captured.value
    assert refused.requirements == (requirement,)
    (card_id,) = refused.request_message_ids
    posted = await context.rows(lambda rows: rows.get(MESSAGE, str(card_id)))
    assert posted.content.request.permissions[0].requirements == (requirement,)
    wire = normalize_vfs_error(refused, "prepared-effect", operation_id=operation_id)
    assert wire.code == "object_permission_required"
    assert wire.category is SyscallErrorCategory.POLICY
    assert wire.details["requirements"] == [requirement.model_dump(mode="json")]
    assert wire.details["pending_approvals"][0]["request_message_id"] == str(card_id)
    shell = shell_boundary_denial(
        {
            "boundary_violation": True,
            "exit_code": 1,
            "stdout": "partial",
            "stderr": "refused",
            "permission_refusals": [
                permission_refusal(refused).model_dump(mode="json")
            ],
        },
        invocation_id="invocation",
    )
    assert shell is not None
    details = ShellBoundaryDenialDetails.model_validate(shell.details)
    restored = details.permission_refusals[0].to_exception()
    assert isinstance(restored, PermissionRequiredError)
    assert restored.requirements == refused.requirements
    assert restored.request_message_ids == refused.request_message_ids


async def test_a_stored_none_does_not_refuse_an_in_sandbox_read(
    context, tmp_path: Path
):
    path = tmp_path / "selected.txt"
    path.write_bytes(b"readable")
    requirement = PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=str(path),
        ),
        level=PermissionLevel.READ,
    )
    rule = ObjectPermissionRule(
        id="explicit-file-none",
        object=requirement.object,
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=context.context_id,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    held = await context.rows(context_record)
    await context.held.happens(
        CHANGE_CONTEXT_PERMISSIONS,
        ChangeContextPermissions(
            context_id=context.context_id,
            expected_revision=held.revision,
            permissions=PermissionConfiguration(rules=(rule,)),
            edit_intent_digest=derive_intent_digest("explicit-file-none"),
            message_id=MessageId("file-none"),
            occurred_at=OccurredAt(context.held.time),
            source=SOURCE,
        ),
    )
    _operation_id, executor = await _effect(context)
    before = await _messages(context)
    await _require(context, executor, requirement, "Read the held file")
    assert await _messages(context) == before


async def test_approval_never_refuses_a_leaving_without_waiting_for_an_answer(
    context,
):
    context.network, context.approval = False, ApprovalPolicy.NEVER
    requirement = _leaving("network")
    operation_id, executor = await _effect(context)
    before = await _messages(context)
    with pytest.raises(PermissionDeniedError) as captured:
        await _require(context, executor, requirement, "Contact the selected API")
    wire = normalize_vfs_error(
        captured.value, "prepared-effect", operation_id=operation_id
    )
    assert wire.code == "object_permission_denied"
    assert wire.details["requirements"] == [requirement.model_dump(mode="json")]
    assert isinstance(wire.details, dict)
    assert "pending_approvals" not in wire.details
    added = [message for message in await _messages(context) if message not in before]
    assert len(added) == 1
    content = added[0].content
    assert isinstance(content.request, ApprovalRequest)
    assert content.request.waits_for_decision is False
    assert content.request.blocks == ()
    assert content.request.permissions[0].requirements == (requirement,)
    assert content.request.always_allow[0].kind.value == "network"


async def test_approval_never_is_not_pending_attention_or_a_waiting_operation(
    context,
):
    context.network, context.approval = False, ApprovalPolicy.NEVER
    requirement = _leaving("network")
    operation_id, executor = await _effect(context)
    before = await _messages(context)
    with pytest.raises(PermissionDeniedError):
        await _require(context, executor, requirement, "Contact the selected API")
    added = [message for message in await _messages(context) if message not in before]
    assert len(added) == 1
    posted = added[0]
    content = posted.content
    assert isinstance(content.request, ApprovalRequest)
    assert content.request.waits_for_decision is False
    assert content.request.always_allow[0].kind.value == "network"
    pending = await context.rows(unanswered_requests)
    assert posted.message_id not in {message.message_id for message in pending}
    assert pending == ()
    claim = str(context.claim.claim_id)
    assert await context.rows(lambda rows: rows.get(CODE_RUN_CLAIM, claim)) is not None
    lifecycle = await context.rows(
        lambda rows: card_lifecycle(rows, content, posted.message_id)
    )
    assert lifecycle.state is InteractionRequestLifecycleState.POLICY_REFUSED


def _shell_refusal():
    error = shell_boundary_denial(
        {
            "boundary_violation": True,
            "exit_code": 1,
            "stdout": "partial",
            "stderr": "refused",
            "denied_path": "/selected/report.csv",
            "writable_roots": ["/workspace"],
        },
        invocation_id="invocation",
    )
    assert error is not None
    return error


def test_a_structural_shell_refusal_carries_output_without_inventing_permission():
    details = ShellBoundaryDenialDetails.model_validate(_shell_refusal().details)
    assert (details.exit_code, details.stdout, details.stderr) == (
        1,
        "partial",
        "refused",
    )
    assert details.permission_refusals == ()


def test_a_plain_non_zero_exit_is_not_a_refusal():
    assert (
        shell_boundary_denial(
            {"exit_code": 3, "stdout": "", "stderr": "no such option"},
            invocation_id="invocation",
        )
        is None
    )
