"""Canonical admission and native shell identity for a command App port."""

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.syscall import (
    AppPortOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.handle_ready import ShellInvocationIdentity
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import OperationId
from pydantic import ValidationError

SHELL_INVOCATION = SyscallName("shell.invocation")


def binding_for_app_origin(
    lineage: ContextLineage, origin: AppPortOperationOrigin
) -> PluginBinding | None:
    leaf = lineage.nodes[-1]
    if (
        leaf.context_id != origin.context_id
        or leaf.paused
        or any(node.lifecycle is not ContextLifecycle.OPEN for node in lineage.nodes)
    ):
        return None
    for node in reversed(lineage.nodes):
        if origin.name in node.declarations.disabled_plugins:
            return None
        for binding in node.declarations.plugin_bindings:
            if binding.name == origin.name:
                if (
                    node.context_id == origin.declaring_context_id
                    and binding.version == origin.version
                    and binding.content_digest == origin.content_digest
                    and binding.binding_message_id == origin.activation_message_id
                ):
                    return binding
                return None
    return None


def app_shell_operation_id(origin: AppPortOperationOrigin) -> OperationId:
    return OperationId(f"handle:shell:{origin.context_id}:app-{origin.call_id}")


def app_shell_identity(
    origin: AppPortOperationOrigin, command: tuple[str, ...]
) -> ShellInvocationIdentity:
    return ShellInvocationIdentity(
        invocation_id=f"app-{origin.call_id}",
        session_id=f"app-{origin.call_id}",
        command=command,
    )


def app_shell_request(identity: ShellInvocationIdentity) -> SyscallRequest:
    return SyscallRequest(
        name=SHELL_INVOCATION,
        result_authority=MessageAuthority.RUNTIME,
        tool_name="shell.spawn",
        arguments={"identity": identity.model_dump(mode="json")},
    )


def app_shell_request_matches(
    origin: AppPortOperationOrigin, operation_id: OperationId, request: SyscallRequest
) -> bool:
    if operation_id != app_shell_operation_id(origin) or not isinstance(
        request.arguments, dict
    ):
        return False
    try:
        identity = ShellInvocationIdentity.model_validate(
            request.arguments.get("identity")
        )
    except ValidationError:
        return False
    return request == app_shell_request(app_shell_identity(origin, identity.command))
