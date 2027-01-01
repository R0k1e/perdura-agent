"""What one call ended with, as its Operation records it and the Agent reads it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from perdura.abi.execution.agent_failure import (
    TOOL_ARGUMENT_INVALID,
    CallOutcome,
    FailureClause,
    OperationRefused,
    ToolArgumentsRefused,
    argument_refusal_details,
    argument_refusal_sentence,
    call_label,
    call_outcome_sentence,
    exception_failure_sentence,
    is_developer_text,
    outcome_unknown_sentence,
    stated_text_sentence,
    validation_issues,
)
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import ContextRegisterMcpServerRequest
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.expected_failure import (
    build_syscall_error,
    expected_syscall_error,
)
from perdura.abi.execution.handle_work import HandleWorkTimedOut
from perdura.abi.execution.permission_failure import permission_failure
from perdura.abi.execution.scope_write import ScopeWriteRefused
from perdura.abi.execution.syscall import (
    OperationOutcomeCertainty,
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallSuccess,
    SandboxSyscallRequest,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallRequest,
    SyscallResult,
    redact_syscall_error,
)
from perdura.abi.execution.tool_outcome import (
    TOOL_OUTCOME_ARGUMENT,
    TOOL_OUTCOME_REPORT,
    TOOL_OUTCOME_SYSCALL,
    ToolOutcomeReport,
    ToolReturned,
)
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.plugin.email_credentials import MicrosoftSignInRequired
from perdura.abi.plugin.events import (
    FILE_WATCH_DIRECTORY_MISSING,
    WEBHOOK_ENDPOINT_NOT_REGISTERED,
    FileWatchDirectoryMissing,
    WebhookEndpointNotRegistered,
)
from perdura.abi.plugin.hooks import HookRefusal
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.mcp_oauth import McpOAuthAuthorizationRequired
from perdura.abi.plugin.media import MediaBoundaryError
from perdura.abi.plugin.runtime_settings import classify_mcp_http_endpoint
from perdura.abi.plugin.security import SecretMaskedError
from perdura.abi.plugin.shell_runtime import ShellCommandOutcomeUnknown
from perdura.abi.plugin.upstream_error import upstream_error_text
from perdura.abi.plugin.webhook import WebhookEndpointRefusal
from perdura.abi.tool.resource_closed import ResourceClosed
from perdura.app.context_actor_access import (
    ContextLineageNotOpen,
    ContextRuntimeUnavailableError,
)
from perdura.app.plugin.activation import (
    PluginActivationFailedError,
    plugin_activation_failure_details,
)
from perdura.app.plugin_host.tool_surfaces import CallableDocumentation
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    UnpublishedHostStorageError,
)
from perdura.infra.runtime.source_reconciliation import SourceRefused
from perdura.kernel.context.open_lineage import ContextLifecycleRefused
from perdura.kernel.context.work.state import WorkTransitionError
from perdura.kernel.instance.context_provisioning import ContextDeletedError
from perdura.kernel.syscall.commands import CALL_TAKEN_BACK
from perdura.kernel.vfs.policy.syscall_guard import KernelOperationTimeoutError
from perdura.primitive.identities import OperationId
from perdura.primitive.text_redaction import (
    redact_exact_json,
    secret_argument_replacements,
)
from pydantic import JsonValue, ValidationError


@dataclass(frozen=True)
class FailingTool:
    """The visible callable a failing syscall served, as the Agent names it."""

    name: str | None
    signature: str | None


def no_callable_documentation(_tool_name: str) -> CallableDocumentation | None:
    """A dispatcher with no registered callables knows no man() page."""
    return None


def failing_tool(
    tool_name: str | None,
    documentation: Callable[[str], CallableDocumentation | None],
) -> FailingTool:
    """The failing callable as man() documents it, when it is registered."""

    found = None if tool_name is None else documentation(tool_name)
    if found is None:
        return FailingTool(name=tool_name, signature=None)
    return FailingTool(name=found.doc_name, signature=found.signature)


def syscall_guard_error(
    expiry: KernelOperationTimeoutError,
    *,
    operation_id: OperationId,
    call: str,
) -> SyscallError:
    """State one guard expiry or refusal as the Agent reads it."""

    return expected_syscall_error(
        expiry.sentence_for(call),
        category=SyscallErrorCategory.TIMEOUT,
        code=SyscallErrorCode(
            "syscall_refused_before_start"
            if expiry.budget.refused
            else "syscall_ceiling_expired"
        ),
        summary=expiry.summary,
        details={"operation_id": str(operation_id), **expiry.details},
    )


def normalize_vfs_error(
    error: Exception,
    adapter: str,
    *,
    operation_id: OperationId,
    tool: FailingTool | None = None,
) -> SyscallError:
    """State one provider failure; never hand the Agent developer text.

    A refused argument is stated by the shared argument renderer. Each typed
    refusal below states its own domain sentence; an exception of any other
    kind is stated by ``exception_failure_sentence`` where its error is built,
    so its developer text stays on ``developer`` and ``details`` for logs and
    the Dashboard.
    """

    if isinstance(error, ToolArgumentsRefused | ValidationError):
        return _argument_refusal(error, adapter, operation_id=operation_id, tool=tool)
    return _normalized_provider_error(
        error, adapter, operation_id=operation_id, tool=tool
    )


def _argument_refusal(
    error: ToolArgumentsRefused | ValidationError,
    adapter: str,
    *,
    operation_id: OperationId,
    tool: FailingTool | None,
) -> SyscallError:
    validation = (
        error.validation_error if isinstance(error, ToolArgumentsRefused) else error
    )
    hints = error.hints if isinstance(error, ToolArgumentsRefused) else {}
    name = None if tool is None else tool.name
    issues = validation_issues(validation, None if tool is None else tool.signature)
    return expected_syscall_error(
        argument_refusal_sentence(name, issues, hints=hints),
        category=SyscallErrorCategory.VALIDATION,
        code=SyscallErrorCode(TOOL_ARGUMENT_INVALID),
        summary=str(validation),
        details={
            "adapter": adapter,
            "operation_id": str(operation_id),
            **argument_refusal_details(name, issues, hints=hints),
        },
    )


def _normalized_provider_error(
    error: Exception,
    adapter: str,
    *,
    operation_id: OperationId,
    tool: FailingTool | None,
) -> SyscallError:
    if isinstance(error, SourceRefused):
        return error.error
    if isinstance(error, UnpublishedHostStorageError):
        # This refusal is structural, not a request for another File grant.
        # The Python adapter supplies the caller's path; never publish an
        # internal Host source path in the wire diagnostic.
        return build_syscall_error(
            error,
            category=SyscallErrorCategory.POLICY,
            code=SyscallErrorCode("file_source_unpublished"),
            summary="Host storage is not published to Agent file I/O",
            agent_sentence=(
                "This path is Host storage, which Agent file I/O cannot reach. No "
                "other path or grant reaches it, so do not request access or "
                "retry. Read your own earlier records with me.history."
            ),
            details={
                "adapter": adapter,
                "operation_id": str(operation_id),
                "exception_type": type(error).__name__,
            },
        )
    if isinstance(error, SecretMaskedError):
        normalized = normalize_vfs_error(
            error.error, adapter, operation_id=operation_id, tool=tool
        )

        def safe_text(value: str) -> str:
            if not any(form in value for form in error.mask.forms):
                return value
            return upstream_error_text(
                body=None,
                text=value,
                error_type=type(error.error).__name__,
                credentials=error.mask.forms,
            ).message

        return normalized.model_copy(
            update={
                "developer": DeveloperDiagnostic(
                    summary=safe_text(normalized.developer.summary)
                ),
                "agent_sentence": safe_text(normalized.agent_sentence),
            }
        )
    policy_failure = permission_failure(error, operation_id=operation_id)
    if policy_failure is not None:
        return policy_failure
    if isinstance(error, ScopeWriteRefused):
        # Who the caller is decided this, so nothing is requestable: the
        # details name who can make the write instead of a permission.
        return build_syscall_error(
            error,
            category=SyscallErrorCategory.POLICY,
            code=SyscallErrorCode(error.code.value),
            summary=str(error),
            agent_sentence=str(error),
            details={
                "adapter": adapter,
                "operation_id": str(operation_id),
                "exception_type": type(error).__name__,
                "operation": error.operation,
                "scope": error.scope.value,
                "caller_context_id": error.caller.context_id,
                "writable_by": [writer.value for writer in error.writable_by],
                "statement": error.statement,
            },
        )
    if isinstance(error, NetworkEgressDenied):
        if error.refusal is not None:
            return normalize_vfs_error(
                error.refusal.to_exception(),
                adapter,
                operation_id=operation_id,
                tool=tool,
            )
        return build_syscall_error(
            error,
            category=SyscallErrorCategory.POLICY,
            code=SyscallErrorCode("network_permission_denied"),
            summary=str(error),
            agent_sentence=str(error),
            details={
                "adapter": adapter,
                "operation_id": str(operation_id),
                "exception_type": type(error).__name__,
            },
        )
    if isinstance(error, PluginActivationFailedError):
        diagnostic = error.record.diagnostic
        return SyscallError(
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode("plugin_activation_failed"),
            developer=DeveloperDiagnostic(summary=str(error)),
            # MBX-011: the plain, field-naming sentence, never str(error)'s
            # developer-log tail (which also carries the activation message
            # id) and never a repr of the recorded diagnostic model.
            agent_sentence=(
                diagnostic.agent_sentence if diagnostic is not None else str(error)
            ),
            details=plugin_activation_failure_details(error),
        )
    if isinstance(error, MediaBoundaryError):
        details = error.diagnostic.model_dump(mode="json")
        details.update(
            {
                "adapter": adapter,
                "operation_id": str(operation_id),
            }
        )
        return SyscallError(
            category=SyscallErrorCategory.VALIDATION,
            code=SyscallErrorCode("media_boundary_error"),
            developer=DeveloperDiagnostic(summary=error.diagnostic.message),
            agent_sentence=stated_text_sentence(
                None,
                error.diagnostic.message,
                FailureClause.DID_NOT_COMPLETE,
                subject="This call",
            ),
            details=details,
        )
    if isinstance(error, WorkTransitionError) and error.phase is not None:
        if error.trigger is None:
            raise ValueError(
                "normalize_vfs_error: structured WorkTransitionError requires "
                f"trigger; phase={error.phase.value!r} adapter={adapter!r}"
            )
        return build_syscall_error(
            error,
            category=SyscallErrorCategory.VALIDATION,
            code=SyscallErrorCode("work_transition_invalid"),
            summary=str(error),
            agent_sentence=str(error),
            details={
                "phase": error.phase.value,
                "trigger": error.trigger,
                "allowed_triggers": list(error.allowed_triggers),
            },
        )
    if isinstance(error, ContextLifecycleRefused | ContextLineageNotOpen):
        refusal = error.refusal if isinstance(error, ContextLineageNotOpen) else error
        return build_syscall_error(
            error,
            category=SyscallErrorCategory.VALIDATION,
            code=SyscallErrorCode(refusal.reason.value),
            summary=str(error),
            agent_sentence=str(error),
            details={
                "adapter": adapter,
                "context_id": str(refusal.context_id),
                "lifecycle": refusal.lifecycle.value,
            },
        )
    if isinstance(error, ContextDeletedError):
        return build_syscall_error(
            error,
            category=SyscallErrorCategory.VALIDATION,
            code=SyscallErrorCode("context_deleted"),
            summary=str(error),
            agent_sentence=str(error),
            details={"adapter": adapter, "context_id": str(error.context_id)},
        )
    if isinstance(error, ContextRuntimeUnavailableError):
        # The addressed Context's owner cannot serve; the caller's own Run
        # is unaffected and reads which Context is down and why.
        return build_syscall_error(
            error,
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode("context_unavailable"),
            summary=str(error),
            agent_sentence=error.agent_sentence,
            details={"adapter": adapter, **error.detail()},
        )
    if isinstance(error, WebhookEndpointNotRegistered):
        return build_syscall_error(
            error,
            category=SyscallErrorCategory.VALIDATION,
            code=SyscallErrorCode(WEBHOOK_ENDPOINT_NOT_REGISTERED),
            summary=str(error),
            agent_sentence=str(error),
            details={"adapter": adapter, "endpoint_id": error.endpoint_id},
        )
    if isinstance(error, FileWatchDirectoryMissing):
        return build_syscall_error(
            error,
            category=SyscallErrorCategory.VALIDATION,
            code=SyscallErrorCode(FILE_WATCH_DIRECTORY_MISSING),
            summary=str(error),
            agent_sentence=str(error),
            details={"adapter": adapter, "directory": error.directory},
        )
    if isinstance(error, WebhookEndpointRefusal):
        return build_syscall_error(
            error,
            category=SyscallErrorCategory.VALIDATION,
            code=SyscallErrorCode(error.code),
            summary=str(error),
            agent_sentence=str(error),
            details={"adapter": adapter, **error.details},
        )
    if isinstance(error, ResourceClosed):
        return build_syscall_error(
            error,
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode(error.code),
            summary=str(error),
            agent_sentence=error.agent_sentence,
            details={
                "adapter": adapter,
                "resource": error.resource,
                "session": error.reason.value,
                **error.identity,
            },
        )
    if isinstance(error, MicrosoftSignInRequired):
        return error.syscall_error(
            {"adapter": adapter, "operation_id": str(operation_id)}
        )
    if isinstance(error, McpOAuthAuthorizationRequired):
        return build_syscall_error(
            error,
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode("mcp_authorization_required"),
            summary=str(error),
            agent_sentence=str(error),
            details={
                "adapter": adapter,
                "exception_type": type(error).__name__,
                "connect_id": error.connect_id,
                "status": "needs_authorization",
            },
        )
    if isinstance(error, OperationRefused):
        return build_syscall_error(
            error,
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode("kernel_operation_refused"),
            summary=error.agent_sentence,
            agent_sentence=error.agent_sentence,
            details={
                "adapter": adapter,
                "exception_type": type(error).__name__,
                **error.details,
            },
        )
    # The raising class name stays a diagnostic detail rather than the code:
    # promoting it would make every rename a silent cross-process contract break.
    return build_syscall_error(
        error,
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("kernel_operation_refused"),
        summary=str(error) or type(error).__name__,
        agent_sentence=exception_failure_sentence(
            None if tool is None else tool.name, error
        ),
        details={"adapter": adapter, "exception_type": type(error).__name__},
    )


def authorization_policy_error(
    *,
    code: str,
    summary: str,
    sentence: str,
    operation_id: OperationId,
) -> SyscallError:
    return expected_syscall_error(
        sentence,
        category=SyscallErrorCategory.POLICY,
        code=SyscallErrorCode(code),
        summary=summary,
        details={"operation_id": str(operation_id)},
    )


def request_call_label(
    request: SyscallRequest | SandboxSyscallRequest,
    replacements: tuple[tuple[str, str], ...],
) -> str:
    """The call as the Agent reads it: its tool and its masked arguments.

    The tool-outcome boundary carries a reported value, not a call's arguments,
    so it names the tool alone.
    """

    tool = request.tool_name or str(request.name)
    if request.name == TOOL_OUTCOME_SYSCALL:
        return call_label(tool) or tool
    return call_label(tool, redact_exact_json(request.arguments, replacements)) or tool


def cancelled_authorization_error(
    *, operation_id: OperationId, call: str
) -> SyscallError:
    """What a call whose card a person cancelled settles on."""

    return authorization_policy_error(
        code="authorization_cancelled",
        summary="The operator cancelled authorization before the effect",
        sentence=call_outcome_sentence(
            call,
            CallOutcome.CANCELLED,
            "the operator cancelled the request before it started",
        ),
        operation_id=operation_id,
    )


def _tool_outcome_report(
    request: SyscallRequest | SandboxSyscallRequest,
) -> ToolOutcomeReport:
    """Validate the one report a visible Tool call's boundary syscall carries."""

    arguments = request.arguments
    if not isinstance(arguments, dict):
        raise ValueError(
            "outcomes._tool_outcome_report: the tool "
            "outcome boundary carries a JSON object; "
            f"tool_name={request.tool_name!r} "
            f"actual_type={type(arguments).__name__}"
        )
    if TOOL_OUTCOME_ARGUMENT not in arguments:
        raise ValueError(
            "outcomes._tool_outcome_report: the tool "
            f"outcome boundary carries its report under {TOOL_OUTCOME_ARGUMENT!r}; "
            f"tool_name={request.tool_name!r} "
            f"actual_keys={sorted(arguments)!r}"
        )
    return TOOL_OUTCOME_REPORT.validate_python(arguments[TOOL_OUTCOME_ARGUMENT])


def reported_tool_outcome(request: SyscallRequest) -> RecordedSyscallOutcome:
    """Turn one visible Tool call's boundary report into its terminal fact.

    The terminal is exactly what the report carries, so the visible Message
    built from it presents the operation's own outcome and no layer substitutes
    another value for what the Agent reads.
    """

    report = _tool_outcome_report(request)
    if isinstance(report, ToolReturned):
        return RecordedSyscallSuccess(result=SyscallResult(value=report.value))
    # A failure the Agent's own exception already describes keeps that
    # description: the Agent reads typed fields off `OperationFailure.error`,
    # and flattening it here would show the mailbox a poorer error than the
    # namespace holds for the same call.
    if report.operation_error is not None:
        return RecordedSyscallFailure(error=report.operation_error)
    category = SyscallErrorCategory.EXTERNAL
    code = SyscallErrorCode("visible_tool_call_failed")
    details: JsonObject = {
        "tool_name": request.tool_name,
        "exception_type": report.exception_type,
    }
    if report.expected:
        # An expected failure the sandbox itself raised states
        # its own sentence; the code and the developer summary are unchanged.
        return RecordedSyscallFailure(
            error=expected_syscall_error(
                report.agent_sentence,
                category=category,
                code=code,
                summary=report.developer.summary,
                details=details,
            )
        )
    return RecordedSyscallFailure(
        error=SyscallError(
            category=category,
            code=code,
            developer=report.developer,
            agent_sentence=report.agent_sentence,
            details=details,
        )
    )


def untrusted_terminal_error(
    error: Exception, *, tool_name: str | None, arguments: JsonValue = None
) -> SyscallError:
    """Describe an effect whose terminal fact the executor could not produce."""
    return SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("effect_terminal_unavailable"),
        developer=DeveloperDiagnostic(
            summary="External effect may have run without a trusted terminal result"
        ),
        agent_sentence=outcome_unknown_sentence(tool_name, arguments),
        expected=True,
        details={
            "exception_type": type(error).__name__,
            "exception_message": str(error),
        },
    )


def hook_refusal_error(refusal: HookRefusal, *, call: str) -> SyscallError:
    cause = " ".join(refusal.summary.split())
    return SyscallError(
        category=SyscallErrorCategory.POLICY,
        code=refusal.code,
        developer=DeveloperDiagnostic(summary=refusal.summary),
        agent_sentence=call_outcome_sentence(
            call,
            CallOutcome.REFUSED,
            None if not cause or is_developer_text(cause) else cause,
        ),
        details=refusal.details,
    )


def redaction_replacements(
    request: SyscallRequest | SandboxSyscallRequest,
    secret_parameters: tuple[str, ...] = (),
) -> tuple[tuple[str, str], ...]:
    """The secrets this call's own arguments carried, derived once.

    The tool-outcome boundary is the one syscall whose arguments are not a
    call's arguments but the value a call produced. The sandbox has already
    redacted that report against the real call's arguments
    (``_published_outcome``), so a second derivation here would have no
    argument to protect and would read the reported value as its own secret:
    a returned field merely *named* like a credential would be replaced in the
    Agent's own record of what it just called.
    """

    if request.name == TOOL_OUTCOME_SYSCALL:
        return ()
    return secret_argument_replacements(request.arguments, secret_parameters)


def redacted_result(
    result: SyscallResult,
    request: SyscallRequest | SandboxSyscallRequest,
    secret_parameters: tuple[str, ...] = (),
) -> SyscallResult:
    replacements = redaction_replacements(request, secret_parameters)
    if not replacements:
        return result
    return SyscallResult(
        value=redact_exact_json(result.value, replacements),
        committed_message_ids=result.committed_message_ids,
    )


def redact_syscall_request(
    request: SyscallRequest, secret_parameters: tuple[str, ...] = ()
) -> SyscallRequest:
    if request.name == ContextHostOperation.REGISTER_MCP_SERVER:
        intent = ContextRegisterMcpServerRequest.model_validate(request.arguments)
        endpoint = classify_mcp_http_endpoint(
            intent.url,
            query_credentials=intent.query_credentials,
            userinfo=intent.userinfo,
        )
        arguments = validate_json_object_projection(
            intent.model_dump(mode="json", exclude_unset=True),
            location="mcp.register canonical public source",
        )
        arguments["url"] = endpoint.declared_url
        request = request.model_copy(update={"arguments": arguments})
        # The visible call masks its original URL as sensitive text. The
        # canonical record retains this already-sanitized public target so
        # a different endpoint cannot compare equal through whole-field masks.
        secret_parameters = tuple(name for name in secret_parameters if name != "url")
    replacements = redaction_replacements(request, secret_parameters)
    if not replacements:
        return request
    return request.model_copy(
        update={
            "arguments": redact_exact_json(request.arguments, replacements),
        }
    )


def redacted_error(
    error: SyscallError,
    request: SyscallRequest | SandboxSyscallRequest,
    secret_parameters: tuple[str, ...] = (),
) -> SyscallError:
    return redact_syscall_error(
        error, redaction_replacements(request, secret_parameters)
    )


_MAY_HAVE_ACTED = "it had started and may have taken effect"


def work_stopped_error(operation_id: OperationId) -> SyscallError:
    return _work_error(
        SyscallErrorCategory.EXTERNAL,
        "handle_work_cancelled",
        f"This work was cancelled; {_MAY_HAVE_ACTED}",
        operation_id,
    )


def call_taken_back_error(operation_id: OperationId) -> SyscallError:
    return _work_error(
        SyscallErrorCategory.EXTERNAL,
        CALL_TAKEN_BACK,
        "This call was cancelled before a person decided on it",
        operation_id,
    )


def unknown_command_error(
    unknown: ShellCommandOutcomeUnknown, *, operation_id: OperationId, call: str
) -> SyscallError:
    return SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("shell_invocation_outcome_unknown"),
        developer=DeveloperDiagnostic(
            summary=f"The command has an unknown outcome: {unknown}"
        ),
        agent_sentence=call_outcome_sentence(
            call, CallOutcome.OUTCOME_UNKNOWN, str(unknown)
        ),
        details={"operation_id": str(operation_id)},
    )


def work_timed_out_error(
    expiry: HandleWorkTimedOut, *, operation_id: OperationId
) -> SyscallError:
    return _work_error(
        SyscallErrorCategory.TIMEOUT,
        "handle_work_timed_out",
        f"This work {expiry}, before it started"
        if expiry.certainty is OperationOutcomeCertainty.NOT_STARTED
        else f"This work {expiry}; {_MAY_HAVE_ACTED}",
        operation_id,
    )


def end_not_recorded_error(
    error: Exception, *, operation_id: OperationId
) -> SyscallError:
    return SyscallError(
        category=SyscallErrorCategory.INTERNAL,
        code=SyscallErrorCode("end_not_recorded"),
        developer=DeveloperDiagnostic(
            summary=(
                f"The result could not be recorded: {type(error).__name__}: {error}"
            )
        ),
        agent_sentence=outcome_unknown_sentence(
            None, cause="its result could not be recorded", subject="This call"
        ),
        details={"operation_id": str(operation_id)},
    )


def _work_error(
    category: SyscallErrorCategory,
    code: str,
    summary: str,
    operation_id: OperationId,
) -> SyscallError:
    return SyscallError(
        category=category,
        code=SyscallErrorCode(code),
        developer=DeveloperDiagnostic(summary=summary),
        agent_sentence=stated_text_sentence(
            None, summary, FailureClause.DID_NOT_COMPLETE, subject="This call"
        ),
        details={"operation_id": str(operation_id)},
    )
