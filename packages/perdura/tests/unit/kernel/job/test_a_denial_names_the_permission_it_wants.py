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
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import SyscallErrorCategory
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
from perdura.app.interaction_use_cases import interaction_request_lifecycle
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    normalize_vfs_error,
)
from perdura.kernel.communication.attention_queries import (
    attention_summary,
    pending_attention,
    pending_owned_interaction,
    pending_requests_for_reader,
)
from perdura.kernel.communication.queries import channel_dashboard_reader_endpoint
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import OperationId

_OUTSIDE = "/srv/perdura-outside/notes.txt"


def _apply_settings(boundary: NativeRunOperationBoundary, **values: object) -> None:
    state = boundary.state
    run = state.runs[-1]
    boundary.state = state.with_execution(
        run.model_copy(
            update={
                "configuration": run.configuration.model_copy(
                    update={
                        "settings": run.configuration.settings.model_copy(update=values)
                    }
                )
            }
        )
    )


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


async def _require(
    boundary: NativeRunOperationBoundary,
    executor,
    requirement: PermissionRequirement,
    reason: str,
) -> None:
    # The admission lock is already held, so a leaving raises instead of waiting.
    async with boundary.coordinator.hold():
        await executor.require_permissions((requirement,), reason=reason)


@pytest.mark.parametrize("kind", ("file", "network"))
async def test_a_native_refusal_publishes_its_actual_object_and_retained_card(
    tmp_path: Path, kind: str
):
    boundary = NativeRunOperationBoundary(tmp_path)
    _apply_settings(boundary, network=False, approval=ApprovalPolicy.ON_REQUEST)
    requirement = _leaving(kind)
    operation_id = OperationId("requesting-effect")
    executor = boundary.executor("prepared.effect", {}, operation_id=operation_id)
    with pytest.raises(PermissionRequiredError) as captured:
        await _require(
            boundary, executor, requirement, "Use this exact prepared object"
        )
    refused = captured.value
    assert refused.requirements == (requirement,)
    (card_id,) = refused.request_message_ids
    posted = boundary.state.communication.posted_message(card_id)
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


async def test_a_stored_none_does_not_refuse_an_in_sandbox_read(tmp_path: Path):
    boundary = NativeRunOperationBoundary(tmp_path)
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
    state = boundary.state
    rule = ObjectPermissionRule(
        id="explicit-file-none",
        object=requirement.object,
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=state.record.context_id,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    boundary.state = state.model_copy(
        update={
            "record": state.record.model_copy(
                update={
                    "declarations": state.record.declarations.model_copy(
                        update={"permissions": PermissionConfiguration(rules=(rule,))}
                    )
                }
            )
        }
    )
    operation_id = OperationId("allowed-read")
    executor = boundary.executor("prepared.effect", {}, operation_id=operation_id)
    before = boundary.state.communication.all_messages()
    await _require(boundary, executor, requirement, "Read the held file")
    assert boundary.state.communication.all_messages() == before


async def test_approval_never_refuses_a_leaving_without_waiting_for_an_answer(
    tmp_path: Path,
):
    boundary = NativeRunOperationBoundary(tmp_path)
    _apply_settings(boundary, network=False, approval=ApprovalPolicy.NEVER)
    requirement = _leaving("network")
    operation_id = OperationId("refused-effect")
    executor = boundary.executor("prepared.effect", {}, operation_id=operation_id)
    before = boundary.state.communication.all_messages()
    with pytest.raises(PermissionDeniedError) as captured:
        await _require(boundary, executor, requirement, "Contact the selected API")
    wire = normalize_vfs_error(
        captured.value, "prepared-effect", operation_id=operation_id
    )
    assert wire.code == "object_permission_denied"
    assert wire.details["requirements"] == [requirement.model_dump(mode="json")]
    assert isinstance(wire.details, dict)
    assert "pending_approvals" not in wire.details
    added = [
        message
        for message in boundary.state.communication.all_messages()
        if message not in before
    ]
    assert len(added) == 1
    content = added[0].content
    assert isinstance(content.request, ApprovalRequest)
    assert content.request.waits_for_decision is False
    assert content.request.blocks == ()
    assert content.request.permissions[0].requirements == (requirement,)
    assert content.request.always_allow[0].kind.value == "network"


async def test_approval_never_is_not_pending_attention_or_a_waiting_operation(
    tmp_path: Path,
):
    boundary = NativeRunOperationBoundary(tmp_path)
    _apply_settings(boundary, network=False, approval=ApprovalPolicy.NEVER)
    requirement = _leaving("network")
    operation_id = OperationId("refused-effect")
    executor = boundary.executor("prepared.effect", {}, operation_id=operation_id)
    before = boundary.state.communication.all_messages()
    with pytest.raises(PermissionDeniedError):
        await _require(boundary, executor, requirement, "Contact the selected API")
    added = [
        message
        for message in boundary.state.communication.all_messages()
        if message not in before
    ]
    assert len(added) == 1
    posted = added[0]
    content = posted.content
    assert isinstance(content.request, ApprovalRequest)
    assert content.request.waits_for_decision is False
    assert content.request.always_allow[0].kind.value == "network"
    communication = boundary.state.communication
    reader = channel_dashboard_reader_endpoint(communication, posted.channel_id)
    assert reader is not None
    readers = frozenset({reader})
    pending = pending_requests_for_reader(
        communication, readers, unanswerable_runs=frozenset()
    )
    assert posted.message_id not in {message.message_id for message in pending}
    assert len(pending) == 1
    assert not isinstance(pending[0].content.request, ApprovalRequest)
    summary = attention_summary(communication, reader, unanswerable_runs=frozenset())
    assert summary.pending_request_count == 1
    assert summary.first_pending_request_message_id == pending[0].message_id
    assert pending_attention(communication, reader) == pending[0]
    owned = pending_owned_interaction(
        communication,
        boundary.state.record.context_id,
        boundary.state.runs[-1].invocation.run_id,
    )
    assert owned == pending[0]
    assert boundary.state.runs[-1].phase is RunPhase.RUNNING
    lifecycle = interaction_request_lifecycle(
        communication=communication,
        delivery=boundary.state.delivery,
        request_message_id=posted.message_id,
        owning_run_phase=boundary.state.runs[-1].phase,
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
