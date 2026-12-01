"""Canonical refusal guides preserve private model configuration boundaries."""

import pytest
from perdura.abi.execution.permission_failure import permission_failure
from perdura.abi.execution.syscall import SyscallResult
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    PermissionDeniedError,
    PermissionDisclosure,
    PermissionDisclosureContext,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionUnavailableError,
    SecretBindingPermissionObject,
)
from perdura.abi.plugin.tool_result import (
    PluginToolResultPayload,
    plugin_tool_result_permission_denial_guides,
)
from perdura.primitive.identities import (
    InstanceId,
    MessageId,
    OperationId,
    SecretBindingId,
    SecretName,
)


@pytest.mark.parametrize("kind", ["required", "denied", "unavailable"])
def test_model_refusal_guides_do_not_reconstruct_endpoint_or_secret_authority(
    kind: str,
) -> None:
    host = "private-model-endpoint.invalid"
    secret_name = SecretName("private_model_credential")
    binding = SecretBindingId("private-model-binding")
    requirements = (
        PermissionRequirement(
            object=NetworkEndpointPermissionObject(
                instance_id=InstanceId("local"),
                namespace=NetworkNamespace.HOST,
                host=host,
                port=443,
            ),
            level=PermissionLevel.READ_WRITE,
        ),
        PermissionRequirement(
            object=SecretBindingPermissionObject(
                instance_id=InstanceId("local"),
                owner=IMProfileOwner(
                    scope=OwnerScopeKind.INSTANCE, owner_id="instance"
                ),
                name=secret_name,
                binding_identity=binding,
            ),
            level=PermissionLevel.READ,
        ),
    )
    disclosure = PermissionDisclosureContext(
        kind=PermissionDisclosure.MODEL_CONFIGURATION, model_id="selected-model"
    )
    if kind == "required":
        refusal = PermissionRequiredError(
            requirements=requirements,
            request_message_ids=(MessageId("retained-card"),) * 2,
            disclosure=disclosure,
        )
    elif kind == "denied":
        refusal = PermissionDeniedError(requirements, disclosure=disclosure)
    else:
        refusal = PermissionUnavailableError(requirements, disclosure=disclosure)
    error = permission_failure(refusal, operation_id=OperationId("effect"))
    assert error is not None
    payload = PluginToolResultPayload(
        operation_id=OperationId("effect"), tool_name="web.search", error=error
    )
    guides = plugin_tool_result_permission_denial_guides(payload, AgentViewContext())
    assert guides
    projected = payload.model_dump_json() + "\n".join(guides)
    for hidden in (host, str(secret_name), str(binding)):
        assert hidden not in projected
    assert isinstance(error.details, dict)
    assert "requirements" not in error.details
    assert "requestable_permissions" not in error.details


def test_successful_tool_result_contributes_no_permission_failure_guide() -> None:
    payload = PluginToolResultPayload(
        operation_id=OperationId("effect"),
        tool_name="web.search",
        result=SyscallResult(value={"found": True}),
    )
    assert (
        plugin_tool_result_permission_denial_guides(payload, AgentViewContext()) == ()
    )
