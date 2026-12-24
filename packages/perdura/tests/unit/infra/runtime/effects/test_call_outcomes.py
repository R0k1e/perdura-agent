"""What a failed call tells the Agent, and what its record keeps of it."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.media import (
    MediaBoundaryError,
    MediaPresentationKind,
    MediaProviderDiagnostic,
)
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    FilesystemPermissionObject,
    NetworkNamespace,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
)
from perdura.abi.plugin.security import SecretMaskedError, secret_mask
from perdura.infra.runtime.effects.outcomes import (
    normalize_vfs_error,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    UnpublishedHostStorageError,
)
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.context.work.state import (
    WorkRefusal,
    WorkTransitionError,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    MessageId,
    OperationId,
)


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


async def _native_network_refusal(tmp_path, *, approval: ApprovalPolicy):
    boundary = NativeRunOperationBoundary(tmp_path)
    _apply_settings(boundary, network=False, approval=approval)
    destination = NetworkDestinationRequirement(host="registry.npmjs.org", port=443)
    requirement = network_endpoint_requirement(
        destination,
        instance_id=LOCAL_INSTANCE_ID,
        namespace=NetworkNamespace.TASK,
        level=PermissionLevel.READ,
    )
    before = boundary.state.communication.all_messages()
    executor = boundary.executor(
        "network.transport", {}, operation_id=OperationId("operation-2")
    )
    authority = TaskEgressAuthority(admission=executor)
    # Admission is already held, so on-request raises the card instead of waiting.
    async with boundary.coordinator.hold():
        with pytest.raises(NetworkEgressDenied) as captured:
            await authority.authorize(destination, level=PermissionLevel.READ)
    if approval is ApprovalPolicy.NEVER:
        added = [
            message
            for message in boundary.state.communication.all_messages()
            if message not in before
        ]
        assert len(added) == 1
        content = added[0].content
        assert isinstance(content.request, ApprovalRequest)
        assert content.request.waits_for_decision is False
        assert content.request.permissions[0].requirements == (requirement,)
    return boundary, requirement, captured.value


async def test_network_denial_keeps_the_exact_requestable_permission(
    tmp_path: Path,
) -> None:
    boundary, requirement, denial = await _native_network_refusal(
        tmp_path, approval=ApprovalPolicy.ON_REQUEST
    )
    normalized = normalize_vfs_error(
        denial, "WebRequestDriver", operation_id=OperationId("operation-2")
    )
    assert normalized.category is SyscallErrorCategory.POLICY
    assert normalized.code == SyscallErrorCode("object_permission_required")
    assert normalized.details["requirements"] == [requirement.model_dump(mode="json")]
    assert denial.refusal is not None
    error = denial.refusal.to_exception()
    assert isinstance(error, PermissionRequiredError)
    (card_id,) = error.request_message_ids
    posted = boundary.state.communication.posted_message(card_id)
    assert posted.content.request.permissions[0].requirements == (requirement,)
    assert normalized.details["pending_approvals"][0]["request_message_id"] == str(
        card_id
    )


def test_media_boundary_error_preserves_structured_diagnostic() -> None:
    error = MediaBoundaryError(
        MediaProviderDiagnostic(
            location="FileResource._plan_media",
            reason="provider does not support PDF presentation",
            path="/task/report.pdf",
            expected_media_type="application/pdf",
            actual_media_type="application/pdf",
            plan_kind=MediaPresentationKind.UNSUPPORTED,
        )
    )

    normalized = normalize_vfs_error(
        error,
        "FileDriver",
        operation_id=OperationId("operation-media"),
    )

    assert normalized.category is SyscallErrorCategory.VALIDATION
    assert normalized.code == SyscallErrorCode("media_boundary_error")
    assert normalized.details["location"] == "FileResource._plan_media"
    assert normalized.details["reason"] == "provider does not support PDF presentation"
    assert normalized.details["path"] == "/task/report.pdf"
    assert normalized.details["expected_media_type"] == "application/pdf"
    assert normalized.details["actual_media_type"] == "application/pdf"
    assert normalized.details["plan_kind"] == "unsupported"


def test_a_work_refusal_keeps_its_code_and_details_and_states_its_sentence() -> None:
    """EXPFAIL-WORK-001: the Work guides read `code` and `details`; only the Agent
    sentence is new."""
    refusal = WorkRefusal(
        "decide_complete_work_item: only an ACTIVE WorkItem may complete; "
        "work_item_id='work-1' phase='completed'",
        agent_sentence='complete() needs an open WorkItem; "ship it" is completed.',
        phase=WorkPhase.COMPLETED,
        trigger="complete",
        allowed_triggers=("start",),
    )

    normalized = normalize_vfs_error(
        refusal, "TaskExecutionProvider", operation_id=OperationId("operation-4")
    )

    assert normalized.code == SyscallErrorCode("work_transition_invalid")
    assert normalized.details == {
        "phase": "completed",
        "trigger": "complete",
        "allowed_triggers": ["start"],
    }
    assert normalized.expected is True
    assert normalized.developer.summary == str(refusal)


def test_used_secret_mask_preserves_the_original_structured_refusal() -> None:
    refusal = WorkRefusal(
        "upstream rejected private credential",
        agent_sentence="The upstream rejected private credential.",
        phase=WorkPhase.COMPLETED,
        trigger="complete",
        allowed_triggers=("start",),
    )
    masked = SecretMaskedError(refusal, secret_mask(("private credential",)))
    original = normalize_vfs_error(
        refusal, "TestProvider", operation_id=OperationId("masked-operation")
    )
    normalized = normalize_vfs_error(
        masked, "TestProvider", operation_id=OperationId("masked-operation")
    )
    assert normalized.code == original.code
    assert normalized.category == original.category
    assert normalized.expected == original.expected
    assert normalized.details == original.details
    assert normalized.developer.summary == "upstream rejected ***"
    assert normalized.agent_sentence == "The upstream rejected ***."
    assert "private credential" not in str(masked)
    assert "private credential" not in repr(masked)


@pytest.mark.parametrize(
    "credential", ("category", "external", "kernel_operation_refused", "code")
)
def test_used_secret_text_cannot_rewrite_failure_schema_or_classification(
    credential: str,
) -> None:
    source = ValueError(f"upstream {credential} rejected")
    original = _normalized(source)
    normalized = _normalized(SecretMaskedError(source, secret_mask((credential,))))
    assert normalized.category is original.category
    assert normalized.code == original.code
    assert normalized.details == original.details
    assert normalized.expected == original.expected
    assert normalized.developer.summary == "upstream *** rejected"


@pytest.mark.parametrize(
    "credential", ("policy", "object_permission_required", "card-1", "requirements")
)
def test_used_secret_text_never_rewrites_canonical_pending_approval_identities(
    credential: str,
) -> None:
    source = PermissionRequiredError(
        requirements=(
            PermissionRequirement(
                object=ContextPermissionObject(
                    instance_id=InstanceId("actual-instance"),
                    context_id=ContextId("actual-target"),
                ),
                level=PermissionLevel.READ,
            ),
        ),
        request_message_ids=(MessageId("card-1"),),
    )
    original = _normalized(source)
    normalized = _normalized(SecretMaskedError(source, secret_mask((credential,))))
    assert normalized.category is original.category
    assert normalized.code == original.code
    assert normalized.details == original.details
    assert normalized.expected == original.expected


def test_used_secret_mask_preserves_nonsecret_public_text_exactly() -> None:
    source = ValueError("  unchanged public message\n")
    assert _normalized(
        SecretMaskedError(source, secret_mask(("category", "code", "card-1")))
    ) == _normalized(source)


def test_a_work_refusal_with_no_phase_still_states_itself() -> None:
    refusal = WorkRefusal("developer text", agent_sentence="One plain sentence.")

    normalized = normalize_vfs_error(
        refusal, "TaskExecutionProvider", operation_id=OperationId("operation-5")
    )

    assert normalized.code == SyscallErrorCode("kernel_operation_refused")
    assert (normalized.expected, normalized.agent_sentence) == (
        True,
        "One plain sentence.",
    )


def test_a_work_invariant_that_states_no_sentence_stays_unexpected() -> None:
    normalized = normalize_vfs_error(
        WorkTransitionError("reduce_ref_added: ref already exists"),
        "TaskExecutionProvider",
        operation_id=OperationId("operation-7"),
    )

    assert normalized.expected is False
    assert normalized.agent_sentence == normalized.developer.summary


def _normalized(error: Exception) -> SyscallError:
    return normalize_vfs_error(
        error, "TestProvider", operation_id=OperationId("operation-8")
    )


async def test_a_denied_file_write_states_what_was_refused_and_whether_anyone_decided(
    tmp_path: Path,
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    requirement = PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path="/srv/perdura-outside/notes.txt",
        ),
        level=PermissionLevel.READ_WRITE,
    )
    executor = boundary.executor(
        "file.write", {}, operation_id=OperationId("file-write")
    )
    _apply_settings(boundary, approval=ApprovalPolicy.ON_REQUEST)
    async with boundary.coordinator.hold():
        with pytest.raises(PermissionRequiredError) as captured:
            await executor.require_permissions(
                (requirement,), reason="Write the held file"
            )
    askable = _normalized(captured.value)
    assert askable.code == SyscallErrorCode("object_permission_required")
    assert askable.expected is True
    assert askable.details["requirements"] == [requirement.model_dump(mode="json")]
    _apply_settings(boundary, approval=ApprovalPolicy.NEVER)
    before = boundary.state.communication.all_messages()
    async with boundary.coordinator.hold():
        with pytest.raises(PermissionDeniedError) as denied:
            await executor.require_permissions(
                (requirement,), reason="Write the held file"
            )
    closed = _normalized(denied.value)
    assert closed.code == SyscallErrorCode("object_permission_denied")
    assert closed.expected is True
    assert closed.category is SyscallErrorCategory.POLICY
    assert isinstance(closed.details, dict)
    assert closed.details["requirements"] == [requirement.model_dump(mode="json")]
    assert "pending_approvals" not in closed.details
    assert boundary.state.communication.all_messages() == before


async def test_a_denied_network_destination_states_the_host_and_port(
    tmp_path: Path,
) -> None:
    _, requirement, denial = await _native_network_refusal(
        tmp_path, approval=ApprovalPolicy.NEVER
    )
    closed_path = _normalized(denial)
    assert closed_path.code == SyscallErrorCode("object_permission_denied")
    assert closed_path.expected is True
    assert closed_path.category is SyscallErrorCategory.POLICY
    assert isinstance(closed_path.details, dict)
    assert closed_path.details["requirements"] == [requirement.model_dump(mode="json")]
    assert "pending_approvals" not in closed_path.details


def test_a_network_refusal_that_is_not_a_permission_decision_stays_unexpected() -> None:
    normalized = _normalized(NetworkEgressDenied("only HTTP(S) URLs are supported"))

    assert normalized.expected is False
    assert normalized.agent_sentence == normalized.developer.summary


def test_only_the_typed_unpublished_source_refusal_is_policy():
    typed = normalize_vfs_error(
        UnpublishedHostStorageError(
            13,
            "Host storage is not published to Agent file I/O",
            "/internal/unpublished.txt",
        ),
        "python-file-io",
        operation_id=OperationId("file-read"),
    )
    assert typed.category is SyscallErrorCategory.POLICY
    assert typed.code == "file_source_unpublished"
    assert "No other path or grant reaches it" in typed.agent_sentence
    assert "me.history" in typed.agent_sentence
    assert "/internal/unpublished.txt" not in typed.model_dump_json()
    assert isinstance(typed.details, dict)
    assert "requestable_permissions" not in typed.details
    assert "pending_approvals" not in typed.details
    unrelated = normalize_vfs_error(
        PermissionError("Unrelated adapter rejection"),
        "another-adapter",
        operation_id=OperationId("unrelated"),
    )
    assert unrelated.category is SyscallErrorCategory.EXTERNAL
    assert unrelated.code == "kernel_operation_refused"
