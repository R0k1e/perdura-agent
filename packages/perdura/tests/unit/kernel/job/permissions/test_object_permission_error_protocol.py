"""Object refusals retain canonical policy data across the syscall boundary."""

import pytest
from perdura.abi.execution.syscall import SyscallErrorCategory
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionDeniedError,
    PermissionDisclosure,
    PermissionDisclosureContext,
    PermissionLevel,
    PermissionRequest,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionUnavailableError,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    normalize_vfs_error,
)
from perdura.primitive.identities import ContextId, InstanceId, MessageId, OperationId
from pydantic import TypeAdapter

_PUBLISHED = TypeAdapter(tuple[PermissionRequest, ...])


def _requirement():
    return PermissionRequirement(
        object=ContextPermissionObject(
            instance_id=InstanceId("local"), context_id=ContextId("target")
        ),
        level=PermissionLevel.READ,
    )


def test_pending_approval_retains_its_exact_object_and_request_identity() -> None:
    requirement = _requirement()
    refused = PermissionRequiredError(
        requirements=(requirement,),
        request_message_ids=(MessageId("retained-request"),),
    )
    error = normalize_vfs_error(
        refused, "VFSDispatcher", operation_id=OperationId("effect")
    )
    assert error.category is SyscallErrorCategory.POLICY
    assert error.code == "object_permission_required"
    assert error.details["pending_approvals"] == [
        {
            "requirement": requirement.model_dump(mode="json"),
            "request_message_id": "retained-request",
            "interaction_intent": "approval",
        }
    ]
    published = _PUBLISHED.validate_python(error.details["requestable_permissions"])
    assert tuple(item.requirements for item in published) == ((requirement,),)


@pytest.mark.parametrize(
    "refusal,code",
    (
        (PermissionDeniedError, "object_permission_denied"),
        (PermissionUnavailableError, "object_permission_unavailable"),
    ),
)
def test_none_and_non_interactive_refusals_offer_no_approval(refusal, code) -> None:
    requirement = _requirement()
    error = normalize_vfs_error(
        refusal((requirement,)), "VFSDispatcher", operation_id=OperationId("effect")
    )
    assert error.category is SyscallErrorCategory.POLICY
    assert error.code == code
    assert error.details["requirements"] == [requirement.model_dump(mode="json")]
    assert not error.details.get("requestable_permissions")
    assert isinstance(error.details, dict)
    assert "pending_approvals" not in error.details


def test_one_model_card_retains_each_requirement_and_publishes_one_identity() -> None:
    first = _requirement()
    second = first.model_copy(update={"level": PermissionLevel.READ_WRITE})
    card = MessageId("shared-model-card")
    refused = PermissionRequiredError(
        requirements=(first, second),
        request_message_ids=(card, card),
        disclosure=PermissionDisclosureContext(
            kind=PermissionDisclosure.MODEL_CONFIGURATION,
            model_id="selected-model",
        ),
    )
    assert refused.requirements == (first, second)
    assert tuple(item.request_message_id for item in refused.pending_approvals) == (
        card,
        card,
    )
    assert refused.request_message_ids == (card,)
    error = normalize_vfs_error(
        refused, "VFSDispatcher", operation_id=OperationId("effect")
    )
    assert error.code == "object_permission_required"
    assert error.details == {
        "operation_id": "effect",
        "model_id": "selected-model",
        "request_message_ids": ["shared-model-card"],
    }
