"""Carry one call out by the driver of its name."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.handle_work import (
    EffectEntry,
    HandleWorkFailed,
    HandleWorkTimedOut,
)
from perdura.abi.execution.run_owned_operations import require_run_owned_operations
from perdura.abi.execution.syscall import (
    OperationOutcomeUnknown,
    RecordedSyscallCancelled,
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallOutcomeUnknown,
    RecordedSyscallSuccess,
    RecordedSyscallTimedOut,
    SyscallRequest,
    SyscallResult,
    recorded_failure_outcome,
    redact_syscall_error,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.permission import PermissionCancelledError
from perdura.abi.plugin.security import SecretMaskedError
from perdura.abi.plugin.shell_runtime import ShellCommandOutcomeUnknown
from perdura.app.plugin_host.tool_surfaces import CallableDocumentation
from perdura.infra.runtime.effects.outcomes import (
    cancelled_authorization_error,
    failing_tool,
    no_callable_documentation,
    normalize_vfs_error,
    request_call_label,
    syscall_guard_error,
    unknown_command_error,
    work_timed_out_error,
)
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.kernel.vfs.policy.syscall_guard import KernelOperationTimeoutError
from perdura.kernel.vfs.port import IVFSDispatcher
from perdura.primitive.identities import MessageId, OperationId
from perdura.primitive.text_redaction import redact_exact_json


@dataclass(frozen=True)
class DriverCall:
    """One call bound to the drivers it may use and the context it runs in.

    A refused argument names the callable as man() documents it.
    """

    dispatcher: IVFSDispatcher
    context: StepKernelCtx
    call: RecordedCall
    callable_documentation: Callable[[str], CallableDocumentation | None] = (
        no_callable_documentation
    )

    async def run(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        entry: EffectEntry | None = None,
    ) -> RecordedSyscallOutcome:
        replacements: tuple[tuple[str, str], ...] = ()
        try:
            if isinstance(request.arguments, dict):
                replacements = self.call.secret_replacements(request.arguments)
            result = await self.dispatcher.dispatch(request, self.context, entry)
        except asyncio.CancelledError as cancelled:
            task = asyncio.current_task()
            if task is None or task.cancelling():
                raise
            # Something the driver waited for was cancelled, not this call. Its
            # caller would otherwise wait for an end that never comes.
            raise RuntimeError(
                "The call lost something it was waiting for"
            ) from cancelled
        except HandleWorkFailed as failed:
            if entry is not None and failed.shell_execution is not None:
                entry.measured(failed.shell_execution)
            return recorded_failure_outcome(
                failed.outcome, redact_syscall_error(failed.error, replacements)
            )
        except HandleWorkTimedOut as expiry:
            return RecordedSyscallTimedOut(
                error=redact_syscall_error(
                    expiry.error
                    or work_timed_out_error(expiry, operation_id=operation_id),
                    replacements,
                )
            )
        except PermissionCancelledError:
            return RecordedSyscallCancelled(
                error=cancelled_authorization_error(
                    operation_id=operation_id,
                    call=request_call_label(request, replacements),
                )
            )
        except OperationOutcomeUnknown as unknown:
            return RecordedSyscallOutcomeUnknown(
                error=redact_syscall_error(unknown.error, replacements)
            )
        except KernelOperationTimeoutError as expiry:
            # The guard's two answers are not failures. A refused call was
            # never dispatched, so nothing ran; a provider cancelled in flight
            # has not been shown to have done nothing, and `OperationFailed`
            # would promise the Agent that the effect did not apply.
            error = redact_syscall_error(
                syscall_guard_error(
                    expiry,
                    operation_id=operation_id,
                    call=request_call_label(request, replacements),
                ),
                replacements,
            )
            if expiry.refused:
                return RecordedSyscallTimedOut(error=error)
            posted_send = await self._accepted_posted_send(request)
            if posted_send is not None:
                return RecordedSyscallSuccess(
                    result=SyscallResult(
                        value=redact_exact_json(posted_send, replacements),
                        committed_message_ids=self.call.committed_message_ids
                        or _posted_ids_from_send_result(posted_send),
                    )
                )
            return RecordedSyscallOutcomeUnknown(error=error)
        except Exception as error:
            cause = error
            while isinstance(cause, SecretMaskedError):
                cause = cause.error
            if isinstance(cause, ShellCommandOutcomeUnknown):
                # Its start or its end got no answer: it may have run.
                return RecordedSyscallOutcomeUnknown(
                    error=redact_syscall_error(
                        unknown_command_error(
                            cause,
                            operation_id=operation_id,
                            call=request_call_label(request, replacements),
                        ),
                        replacements,
                    )
                )
            normalized_error = normalize_vfs_error(
                error,
                type(self.dispatcher).__name__,
                operation_id=operation_id,
                tool=failing_tool(request.tool_name, self.callable_documentation),
            )
            return RecordedSyscallFailure(
                error=redact_syscall_error(normalized_error, replacements)
            )
        return RecordedSyscallSuccess(
            result=SyscallResult(
                value=redact_exact_json(result.value, replacements),
                # Read from the call rather than from `value`: the call is
                # the side that posted them.
                committed_message_ids=self.call.committed_message_ids,
            )
        )

    async def _accepted_posted_send(self, request: SyscallRequest) -> JsonObject | None:
        """The receipt of a send this call already committed."""

        arguments = request.arguments
        if str(request.name) != ChannelOperation.SEND.value or not isinstance(
            arguments, dict
        ):
            return None
        operations = require_run_owned_operations(self.context)
        return await operations.messaging.accepted_channel_send_result(arguments)


def _posted_ids_from_send_result(result: JsonObject) -> tuple[MessageId, ...]:
    message_id = result.get("message_id")
    if not isinstance(message_id, str) or not message_id.strip():
        return ()
    return (MessageId(message_id.strip()),)
