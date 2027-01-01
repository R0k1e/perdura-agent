"""A permission refusal is where the Agent learns the permission rules.

Every object permission refusal reaches the Agent through one shape and states
exactly one of two things: an approval request is pending with the user, or
the refusal is final. The cases read the refusal kind and which shared
statement the Agent's sentence carries, never the sentence's wording.
"""

import pytest
from perdura.abi.execution.permission_failure import permission_failure
from perdura.abi.execution.syscall import SyscallError
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.permission import (
    FINAL_REFUSAL_STATEMENT,
    NON_INTERACTIVE_REFUSAL_SENTENCE,
    PENDING_REFUSAL_STATEMENT,
    ContextPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.abi.plugin.permission_refusal import permission_refusal
from perdura.abi.plugin.shell_denial import shell_boundary_denial
from perdura.primitive.identities import ContextId, InstanceId, MessageId, OperationId


def _requirement(name: str = "target") -> PermissionRequirement:
    return PermissionRequirement(
        object=ContextPermissionObject(
            instance_id=InstanceId("local"), context_id=ContextId(name)
        ),
        level=PermissionLevel.READ,
    )


def _pending(name: str = "target") -> PermissionRequiredError:
    return PermissionRequiredError(
        requirements=(_requirement(name),),
        request_message_ids=(MessageId(f"card-{name}"),),
    )


_FINAL = (
    PermissionDeniedError((_requirement(),)),
    PermissionDeniedError((_requirement(),), writable_roots_only=True),
    PermissionUnavailableError((_requirement(),)),
    PermissionUnavailableError(
        (_requirement(),), reason=PermissionUnavailableReason.SOURCE_NOT_LIVE
    ),
)


def _states(error: SyscallError) -> tuple[bool, bool]:
    return (
        PENDING_REFUSAL_STATEMENT in error.agent_sentence,
        FINAL_REFUSAL_STATEMENT in error.agent_sentence,
    )


def _refused(error: Exception) -> SyscallError:
    refused = permission_failure(error, operation_id=OperationId("effect"))
    assert refused is not None
    assert refused.expected is True
    return refused


def test_a_missing_permission_states_that_the_request_is_pending() -> None:
    refused = _refused(_pending())

    assert refused.code == "object_permission_required"
    assert isinstance(refused.details, dict)
    assert refused.details["pending_approvals"]
    assert _states(refused) == (True, False)


@pytest.mark.parametrize("error", _FINAL)
def test_a_refusal_nobody_can_answer_states_that_it_is_final(
    error: Exception,
) -> None:
    refused = _refused(error)

    assert refused.code in {"object_permission_denied", "object_permission_unavailable"}
    assert isinstance(refused.details, dict)
    assert "pending_approvals" not in refused.details
    assert _states(refused) == (False, True)


@pytest.mark.parametrize("error", (_pending(), *_FINAL))
def test_a_refused_network_egress_states_the_same_as_its_refusal(
    error: PermissionRequiredError | PermissionDeniedError | PermissionUnavailableError,
) -> None:
    denied = NetworkEgressDenied("refused", refusal=permission_refusal(error))

    assert denied.agent_sentence == error.agent_sentence


def test_a_shell_refusal_states_each_statement_once() -> None:
    refusals = (
        permission_refusal(_pending("first")),
        permission_refusal(_pending("second")),
        permission_refusal(PermissionDeniedError((_requirement("third"),))),
    )
    denial = shell_boundary_denial(
        {
            "exit_code": 1,
            "stdout": "",
            "stderr": "",
            "permission_refusals": [r.model_dump(mode="json") for r in refusals],
        },
        invocation_id="invocation",
    )

    assert denial is not None
    assert denial.agent_sentence.count(PENDING_REFUSAL_STATEMENT) == 1
    assert denial.agent_sentence.count(FINAL_REFUSAL_STATEMENT) == 1


def test_non_interactive_refusal_shares_one_constant() -> None:
    error = PermissionUnavailableError((_requirement(),))

    assert str(error) == NON_INTERACTIVE_REFUSAL_SENTENCE
    assert f"{NON_INTERACTIVE_REFUSAL_SENTENCE}." in error.agent_sentence
