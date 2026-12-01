"""Record asynchronous results through the native Host Handle producer."""

from perdura.abi.execution.syscall import OperationOutcome, SyscallResult
from perdura.abi.json import JsonValue
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithResult,
    HandleOperationSubmission,
    ShellInvocationIdentity,
)
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import OperationId

from helpers.builtin_plugins import builtin_registry
from helpers.native_run_operation_boundary import NativeRunOperationBoundary


def bind_handle_runtime(boundary: NativeRunOperationBoundary) -> None:
    """Bind actual builtin producer declarations to this admitted owner Run."""
    dispatcher = VFSDispatcher()
    drivers = RuntimeDriverRegistry(dispatcher, browser_driver=None)
    boundary.bind_installed_runtime(builtin_registry(), drivers, dispatcher)


async def native_handle_result(
    boundary: NativeRunOperationBoundary,
    *,
    source_operation_id: OperationId,
    operation_id: OperationId,
    result: JsonValue = None,
):
    identity = ShellInvocationIdentity(
        invocation_id=str(operation_id), session_id="result-session", command=("true",)
    )
    source = boundary.executor(
        "shell.spawn",
        {"session_id": identity.session_id, "command": list(identity.command)},
        operation_id=source_operation_id,
    )
    await source.submit_handle_operation(
        HandleOperationSubmission(
            operation_id=operation_id,
            identity=identity,
            operation="shell.invocation",
            timeout_seconds=None,
        )
    )
    if result is not None:
        await source.complete_handle_operation(
            HandleCompletionWithResult(
                operation_id=operation_id,
                identity=identity,
                operation="shell.invocation",
                status=OperationOutcome.SUCCEEDED,
                result=SyscallResult(value=result),
            )
        )
    return source, boundary.state.operations.require(operation_id), identity
