"""Shell failures retain the exact network authority decision and card pairs.

A command that exits 0 is not refused: what it met stays on its result.
"""

import pytest
from perdura.abi.execution.syscall import SyscallError
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    PendingObjectApproval,
    PermissionLevel,
    PermissionRequirement,
    PermissionUnavailableReason,
)
from perdura.abi.plugin.permission_refusal import (
    DeniedPermissionRefusal,
    PendingPermissionRefusal,
    UnavailablePermissionRefusal,
)
from perdura.abi.plugin.shell_denial import (
    ShellBoundaryDenialDetails,
    shell_boundary_denial,
    shell_command_result,
)
from perdura.plugins.builtin.shell.driver import ShellBoundaryDenied
from perdura.primitive.identities import InstanceId, MessageId

_REQUIREMENT = PermissionRequirement(
    object=NetworkEndpointPermissionObject(
        instance_id=InstanceId("shell-instance"),
        namespace=NetworkNamespace.TASK,
        host="example.test",
        port=443,
    ),
    level=PermissionLevel.READ_WRITE,
)
_REFUSALS = (
    PendingPermissionRefusal(
        pending_approvals=(
            PendingObjectApproval(
                requirement=_REQUIREMENT, request_message_id=MessageId("retained-card")
            ),
        )
    ),
    DeniedPermissionRefusal(requirements=(_REQUIREMENT,)),
    UnavailablePermissionRefusal(
        requirements=(_REQUIREMENT,), reason=PermissionUnavailableReason.SOURCE_NOT_LIVE
    ),
    UnavailablePermissionRefusal(
        requirements=(_REQUIREMENT,), reason=PermissionUnavailableReason.NON_INTERACTIVE
    ),
)


@pytest.mark.parametrize("refusal", _REFUSALS)
def test_shell_failure_preserves_canonical_refusal_without_creating_another_request(
    refusal,
):
    error = shell_boundary_denial(
        {
            "exit_code": 7,
            "stdout": "already emitted",
            "stderr": "connection refused",
            "permission_refusals": [refusal.model_dump(mode="json")],
        },
        invocation_id="invocation",
    )
    assert error is not None
    restored = SyscallError.model_validate_json(error.model_dump_json())
    failure = ShellBoundaryDenied(restored)
    assert failure.permission_refusals == (refusal,)
    assert failure.stdout == "already emitted"
    assert failure.stderr == "connection refused"
    assert failure.exit_code == 7


def test_one_shell_invocation_retains_distinct_pending_cards_for_one_endpoint():
    first = _REFUSALS[0]
    second = PendingPermissionRefusal(
        pending_approvals=(
            PendingObjectApproval(
                requirement=_REQUIREMENT, request_message_id=MessageId("another-card")
            ),
        )
    )
    error = shell_boundary_denial(
        {
            "exit_code": 1,
            "permission_refusals": [
                first.model_dump(mode="json"),
                second.model_dump(mode="json"),
            ],
        },
        invocation_id="invocation",
    )
    assert error is not None
    details = ShellBoundaryDenialDetails.model_validate(error.details)
    assert details.permission_refusals == (first, second)


def test_an_ordinary_command_failure_is_not_a_permission_refusal():
    assert (
        shell_boundary_denial(
            {"exit_code": 1, "stderr": "application refused its input"},
            invocation_id="ordinary-failure",
        )
        is None
    )


@pytest.mark.parametrize("refusal", _REFUSALS)
def test_a_command_that_exits_0_after_a_refused_request_is_not_refused(refusal):
    data = {
        "exit_code": 0,
        "stdout": "installed",
        "stderr": "",
        "permission_refusals": [refusal.model_dump(mode="json")],
    }

    assert shell_boundary_denial(data, invocation_id="installer") is None
    result = shell_command_result(data)
    assert (result.exit_code, result.stdout) == (0, "installed")
    assert len(result.refusals) == 1


def test_a_command_that_exits_0_after_a_refused_path_is_not_refused():
    data = {
        "exit_code": 0,
        "stdout": "scanned",
        "stderr": "find: '/protected': Permission denied",
        "boundary_violation": True,
        "denied_path": "/protected",
        "writable_roots": ["/workspace"],
        "guidance": "The sandbox refused reading '/protected'.",
    }

    assert shell_boundary_denial(data, invocation_id="scan") is None
    assert len(shell_command_result(data).refusals) == 1


def test_a_command_that_met_no_refusal_has_none():
    result = shell_command_result({"exit_code": 3, "stdout": "", "stderr": "no"})

    assert result.refusals == []
