"""Recorded execution boundary for sandbox-originated external effects."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from uuid import uuid4

import anyio
from loguru import logger
from perdura.abi.context import ContextLifecycle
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
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.context_operations import (
    CONTEXT_CREATION_OPERATIONS,
    ContextHostOperation,
    ContextRegisterMcpServerRequest,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.effect_deadline import (
    bind_effect_barrier,
    bind_effect_deadline,
    bind_effect_deadline_scope,
    bind_step_stop_remaining,
    effect_deadline_extension,
)
from perdura.abi.execution.expected_failure import (
    build_syscall_error,
    expected_syscall_error,
)
from perdura.abi.execution.file_write_capture import CapturedFileWrite
from perdura.abi.execution.permission_failure import permission_failure
from perdura.abi.execution.run_owned_operations import (
    EventOperation,
    require_run_owned_operations,
)
from perdura.abi.execution.sandbox import SyscallHandlerStepAbort
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.execution.scope_write import ScopeWriteRefused
from perdura.abi.execution.syscall import (
    AUTHORIZATION_WAIT_DEFERRED,
    CodeOperationOrigin,
    CodeRunOperationOrigin,
    OperationAuthorizationState,
    OperationOrigin,
    OperationOutcomeUnknown,
    OperationPhase,
    OperationRecord,
    RecordedSyscallCancelled,
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallOutcomeUnknown,
    RecordedSyscallSuccess,
    RecordedSyscallTimedOut,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
    redact_syscall_error,
)
from perdura.abi.execution.syscall_budget import HOOK_TIMEOUT_SECONDS
from perdura.abi.execution.tool_outcome import (
    TOOL_OUTCOME_ARGUMENT,
    TOOL_OUTCOME_REPORT,
    TOOL_OUTCOME_SYSCALL,
    ToolOutcomeReport,
    ToolReturned,
)
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.email_credentials import MicrosoftSignInRequired
from perdura.abi.plugin.events import (
    FILE_WATCH_DIRECTORY_MISSING,
    WEBHOOK_ENDPOINT_NOT_REGISTERED,
    FileWatchDirectoryMissing,
    WebhookEndpointNotRegistered,
    registered_subscription_id,
)
from perdura.abi.plugin.hooks import (
    HookInput,
    HookPhase,
    HookRefusal,
    HookRegistry,
    HookResult,
    SelectedHook,
    ToolPostUseHookInput,
    ToolPreUseHookInput,
)
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
)
from perdura.abi.plugin.mcp_oauth import McpOAuthAuthorizationRequired
from perdura.abi.plugin.media import MediaBoundaryError
from perdura.abi.plugin.permission import (
    PermissionCancelledError,
    PermissionWaitDeferredError,
)
from perdura.abi.plugin.runtime_settings import classify_mcp_http_endpoint
from perdura.abi.plugin.security import SecretMaskedError
from perdura.abi.plugin.upstream_error import upstream_error_text
from perdura.abi.plugin.webhook import WebhookEndpointRefusal
from perdura.abi.tool.resource_closed import ResourceClosed
from perdura.app.context_actor_access import (
    ContextActorAccess,
    ContextLineageNotOpen,
    ContextRuntimeUnavailableError,
)
from perdura.app.plugin.activation import (
    PluginActivationFailedError,
    plugin_activation_failure_details,
)
from perdura.infra.runtime.execution.long_text_spill import (
    resolve_json_value,
    spill_json_value,
)
from perdura.infra.runtime.execution.pre_effect_authorization import (
    AuthorizationVerdict,
    approval_verdict,
    caller_bound_handle_operation,
    note_authorization,
    resume_allowed,
)
from perdura.infra.runtime.execution.python_value_syscall import (
    SandboxSyscallArgumentNormalizer,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    UnpublishedHostStorageError,
)
from perdura.kernel.actor.ref import ActorCaller, actor_caller
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
)
from perdura.kernel.communication.queries import interaction_response_for, message_by_id
from perdura.kernel.context.code_run_state import (
    WORKSPACE_HANDOFF_SYSCALL,
    CodeRunClaim,
    WorkspaceHandoffArguments,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.open_lineage import ContextLifecycleRefused
from perdura.kernel.context.permissions import (
    GoalApprovalGrants,
    bind_allow_once_goal,
    note_allow_once,
    note_task_grants,
    record_answer_grants,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.state import WorkTransitionError, WorkWaitRefusal
from perdura.kernel.execution.admitted_history import HistoryOutsideWindow
from perdura.kernel.execution.captured_write_messages import captured_write_arguments
from perdura.kernel.execution.namespace_state import StepRuntimeMailboxHandleBinding
from perdura.kernel.execution.python_value import PythonValueRepository
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.instance.context_provisioning import ContextDeletedError
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_CANCELLED,
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_FAILURE,
    RECORD_SYSCALL_OUTCOME_UNKNOWN,
    RECORD_SYSCALL_REQUEST,
    RECORD_SYSCALL_SUCCESS,
    RECORD_SYSCALL_TIMED_OUT,
    RecordSyscallCancelled,
    RecordSyscallExecutionStarted,
    RecordSyscallFailure,
    RecordSyscallOutcomeUnknown,
    RecordSyscallRequest,
    RecordSyscallSuccess,
    RecordSyscallTimedOut,
)
from perdura.kernel.syscall.identity import derive_syscall_command_id
from perdura.kernel.syscall.outcome_lookup import lookup_recorded_outcome
from perdura.kernel.vfs.policy.syscall_guard import KernelOperationTimeoutError
from perdura.kernel.vfs.port import IVFSDispatcher
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
    StepId,
)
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


class CallableDocumentationLike(Protocol):
    @property
    def doc_name(self) -> str: ...

    @property
    def signature(self) -> str: ...


def no_callable_documentation(_tool_name: str) -> CallableDocumentationLike | None:
    """A dispatcher with no registered callables knows no man() page."""
    return None


def failing_tool(
    tool_name: str | None,
    documentation: Callable[[str], CallableDocumentationLike | None],
) -> FailingTool:
    """The failing callable as man() documents it, when it is registered."""

    found = None if tool_name is None else documentation(tool_name)
    if found is None:
        return FailingTool(name=tool_name, signature=None)
    return FailingTool(name=found.doc_name, signature=found.signature)


@runtime_checkable
class MailboxHandleBindingReceiver(Protocol):
    def bind_mailbox_handles(
        self, step_id: StepId, bindings: tuple[StepRuntimeMailboxHandleBinding, ...]
    ) -> None: ...


class SandboxSyscallExecutor(Protocol):
    async def execute(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
        step_index: int | None = None,
    ) -> RecordedSyscallOutcome: ...

    async def build_context(
        self,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
    ) -> StepKernelCtx: ...

    async def dispatch_unrecorded(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
    ) -> SyscallResult: ...


@runtime_checkable
class CommittedMessageReporter(Protocol):
    """A Task-owned operation port that reports the Messages it committed.

    Stated structurally rather than as one concrete executor: what this boundary
    needs is the report, and binding it to a class would make every other
    implementation of the operation port — including the ones tests substitute —
    unusable here for a reason that has nothing to do with the report.
    """

    @property
    def committed_message_ids(self) -> tuple[MessageId, ...]: ...


@runtime_checkable
class PostedChannelSendAcceptor(Protocol):
    """A Task-owned port that can reconstitute a SEND already in the Job log."""

    def accepted_channel_send_result(
        self, arguments: JsonObject
    ) -> JsonObject | None: ...


class StepKernelContextFactory(Protocol):
    def __call__(
        self,
        *,
        request: SyscallRequest,
        operation_id: OperationId,
        operation_origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
        step_index: int | None = None,
    ) -> StepKernelCtx: ...


@dataclass(frozen=True)
class _EffectDispatch:
    """One live effect, its canonical outcome, and the driver's own answer."""

    outcome: RecordedSyscallOutcome
    error: Exception | None = None
    value: SyscallResult | None = None


@dataclass(frozen=True)
class BoundVfsSyscallExecutor:
    """Bind direct VFS dispatch to one committed live Step context."""

    dispatcher: IVFSDispatcher
    context_factory: StepKernelContextFactory

    def bind_host_effect_recorder(
        self, recorder: RecordedSandboxSyscallDispatcher
    ) -> None:
        """Attach the one canonical recorder for host-triggered effects.

        Eager connect and list run before any sandbox syscall. Admission reads
        the operation this recorder commits; a second recorder would make that
        operation's owner ambiguous.
        """

        bound = getattr(self, "_host_effect_recorder", None)
        if bound is not None and bound is not recorder:
            raise RuntimeError(
                "recorded_syscall_dispatcher.py:BoundVfsSyscallExecutor."
                "bind_host_effect_recorder: a host effect recorder is already bound"
            )
        object.__setattr__(self, "_host_effect_recorder", recorder)

    def bind_mailbox_handles(
        self, step_id: StepId, bindings: tuple[StepRuntimeMailboxHandleBinding, ...]
    ) -> None:
        if not isinstance(self.context_factory, MailboxHandleBindingReceiver):
            raise TypeError("Live Context factory cannot retain Host mailbox bindings")
        self.context_factory.bind_mailbox_handles(step_id, bindings)

    async def build_context(
        self,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
    ) -> StepKernelCtx:
        """Build one live StepKernelCtx without dispatching any kernel op.

        Lets a host-triggered caller read task-scoped config (e.g.
        ``ctx.resolve_runtime_config``) through the exact same context a real
        kernel op would receive, before deciding whether to dispatch one.
        """
        return self.context_factory(
            # No kernel op is dispatched with this request; it only satisfies
            # the context factory's own required shape.
            request=SyscallRequest(
                name="host.context.build",
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            operation_id=operation_id,
            operation_origin=origin,
            step_id=step_id,
            deadline=deadline,
        )

    async def dispatch_unrecorded(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
    ) -> SyscallResult:
        """Run one host-triggered kernel op and preserve the driver's exception.

        A bound ``RecordedSandboxSyscallDispatcher`` commits the canonical
        request and execution-started facts first. Admission then sees that
        owned executing operation. The original exception still propagates, so
        a config-shape failure stays distinct from a live transport failure.
        With no recorder bound, the call dispatches without a log. That is the
        direct kernel fixture, which has no Context operation log.
        """

        recorder = getattr(self, "_host_effect_recorder", None)
        if isinstance(recorder, RecordedSandboxSyscallDispatcher):
            return await recorder.record_host_effect(
                self,
                request,
                operation_id=operation_id,
                origin=origin,
                step_id=step_id,
                deadline=deadline,
            )
        context = self.context_factory(
            request=request,
            operation_id=operation_id,
            operation_origin=origin,
            step_id=step_id,
            deadline=deadline,
        )
        return await self.dispatcher.dispatch(request, context)

    async def execute(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
        step_index: int | None = None,
    ) -> RecordedSyscallOutcome:
        context = self.context_factory(
            request=request,
            operation_id=operation_id,
            operation_origin=origin,
            step_id=step_id,
            deadline=deadline,
            step_index=step_index,
        )
        return (
            await self._call_effect(request, context, operation_id=operation_id)
        ).outcome

    def _failing_tool(self, request: SyscallRequest) -> FailingTool:
        recorder = getattr(self, "_host_effect_recorder", None)
        if isinstance(recorder, RecordedSandboxSyscallDispatcher):
            return recorder.failing_tool(request.tool_name)
        return FailingTool(name=request.tool_name, signature=None)

    async def _call_effect(
        self,
        request: SyscallRequest,
        context: StepKernelCtx,
        *,
        operation_id: OperationId,
    ) -> _EffectDispatch:
        replacements: tuple[tuple[str, str], ...] = ()
        operations = require_run_owned_operations(context)
        if not isinstance(operations, CommittedMessageReporter):
            raise TypeError(
                "recorded_syscall_dispatcher.py:"
                "BoundVfsSyscallExecutor.execute: a recorded syscall requires an "
                "operation port that reports the Messages it committed; "
                f"operation_id={operation_id!r} name={request.name!r} "
                f"actual_type={type(operations).__qualname__!r}"
            )
        try:
            if isinstance(request.arguments, dict):
                replacements = operations.secret_replacements(request.arguments)
            result = await self.dispatcher.dispatch(request, context)
        except PermissionCancelledError as cancelled:
            return _EffectDispatch(
                outcome=RecordedSyscallCancelled(
                    error=cancelled_authorization_error(
                        cancelled,
                        operation_id=operation_id,
                        call=_request_call_label(request, replacements),
                    )
                ),
                error=cancelled,
            )
        except OperationOutcomeUnknown as unknown:
            return _EffectDispatch(
                outcome=RecordedSyscallOutcomeUnknown(
                    error=redact_syscall_error(unknown.error, replacements)
                ),
                error=unknown,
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
                    call=_request_call_label(request, replacements),
                ),
                replacements,
            )
            if expiry.refused:
                return _EffectDispatch(
                    outcome=RecordedSyscallTimedOut(error=error), error=expiry
                )
            posted_send = _accepted_posted_send(operations, request)
            if posted_send is not None:
                return _EffectDispatch(
                    outcome=RecordedSyscallSuccess(
                        result=SyscallResult(
                            value=redact_exact_json(posted_send, replacements),
                            committed_message_ids=operations.committed_message_ids
                            or _posted_ids_from_send_result(posted_send),
                        )
                    )
                )
            return _EffectDispatch(
                outcome=RecordedSyscallOutcomeUnknown(error=error), error=expiry
            )
        except Exception as error:
            normalized_error = normalize_vfs_error(
                error,
                type(self.dispatcher).__name__,
                operation_id=operation_id,
                tool=self._failing_tool(request),
            )
            return _EffectDispatch(
                outcome=RecordedSyscallFailure(
                    error=redact_syscall_error(normalized_error, replacements)
                ),
                error=error,
            )
        return _EffectDispatch(
            outcome=RecordedSyscallSuccess(
                result=SyscallResult(
                    value=redact_exact_json(result.value, replacements),
                    # Read from the executor rather than from `value`: the executor
                    # is the side that posted them, and one executor serves exactly
                    # this operation.
                    committed_message_ids=operations.committed_message_ids,
                )
            ),
            value=result,
        )


def _accepted_posted_send(
    operations: CommittedMessageReporter,
    request: SyscallRequest,
) -> JsonObject | None:
    if str(request.name) != ChannelOperation.SEND.value:
        return None
    if not isinstance(operations, PostedChannelSendAcceptor):
        return None
    arguments = request.arguments
    if not isinstance(arguments, dict):
        return None
    return operations.accepted_channel_send_result(arguments)


def _posted_ids_from_send_result(result: JsonObject) -> tuple[MessageId, ...]:
    message_id = result.get("message_id")
    if not isinstance(message_id, str) or not message_id.strip():
        return ()
    return (MessageId(message_id.strip()),)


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
            if expiry.refused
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
    if isinstance(error, HistoryOutsideWindow):
        return build_syscall_error(
            error,
            category=SyscallErrorCategory.POLICY,
            code=SyscallErrorCode("history_outside_window"),
            summary=str(error),
            agent_sentence=error.agent_sentence,
            details={
                "reading_step": error.reading_step,
                "window_floor": error.floor,
                "target_context_id": str(error.target_context_id),
                "requested_step": error.requested_step,
            },
        )
    if isinstance(error, UnpublishedHostStorageError):
        # This refusal is structural, not a request for another File grant.
        # The Python adapter supplies the caller's path; never publish an
        # internal Host source path in the wire diagnostic.
        return build_syscall_error(
            error,
            category=SyscallErrorCategory.POLICY,
            code=SyscallErrorCode("file_source_unpublished"),
            summary="Host storage is not published to Agent file I/O",
            agent_sentence="This path is Host storage, which Agent file I/O cannot reach.",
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
    if isinstance(error, WorkWaitRefusal):
        # Not an FSM phase/trigger violation: the transition this refusal
        # names is legal from the WorkItem's phase, and its own precondition
        # is what did not hold. Checked before the generic WorkTransitionError
        # branch, which requires a trigger this subclass never carries, and
        # given its own code for the reason recorded beside
        # WorkCompletionCheckFailedError: without one it collapses into
        # kernel_operation_refused and reaches no guide.
        return build_syscall_error(
            error,
            category=SyscallErrorCategory.VALIDATION,
            code=SyscallErrorCode("work_wait_refused"),
            summary=str(error),
            agent_sentence=str(error),
            details={
                "adapter": adapter,
                "phase": error.phase.value if error.phase is not None else None,
            },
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


class VisibleToolOwnerResolver(Protocol):
    def __call__(self, tool_name: str) -> PluginName | None: ...


class CallableResultAuthorityResolver(Protocol):
    """The result authority the registered callable of this name declares."""

    def __call__(self, callable_name: str, /) -> MessageAuthority: ...


class CodeWorkspaceHandoff(Protocol):
    async def __call__(
        self,
        *,
        claim: CodeRunClaim,
        operation_id: OperationId,
        workspace_context_id: ContextId,
        instruction: str,
    ) -> MessageId: ...


class OperationOriginResolver(Protocol):
    def __call__(self, request: SandboxSyscallRequest) -> OperationOrigin: ...


def step_operation_origin(request: SandboxSyscallRequest) -> OperationOrigin:
    if request.code_run_origin is not None:
        raise ValueError("CodeRun syscalls must use their own effect authority")
    return StepOperationOrigin(step_id=request.step_id)


_AUTHORIZATION_COMMAND_BUDGET_SECONDS = 30.0


class EffectBarrierRefused(Exception):
    """This task cannot be the one that enters the provider for the operation."""


@dataclass(frozen=True, eq=False)
class _EffectStartClaim:
    """One task's single pass into a provider, or the receipt that pass returned.

    The owner is the task that claimed the transition. A child task does not
    inherit this object, and a receipt is not permission to enter again.
    """

    owner: anyio.TaskInfo
    goal_epoch: int
    receipt: RecordedSyscallSuccess | None = None


def _authorization_policy_error(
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


def _request_call_label(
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
    cancelled: PermissionCancelledError, *, operation_id: OperationId, call: str
) -> SyscallError:
    """What a call that stopped waiting for authorization settles on.

    A deferred wait is not an operator decision: the card is still pending and
    the call did not run.
    """

    if isinstance(cancelled, PermissionWaitDeferredError):
        return _authorization_policy_error(
            code=AUTHORIZATION_WAIT_DEFERRED,
            summary="The call stopped waiting for authorization before a decision",
            sentence=call_outcome_sentence(call, CallOutcome.AWAITING_APPROVAL),
            operation_id=operation_id,
        )
    return _authorization_policy_error(
        code="authorization_cancelled",
        summary="The operator cancelled authorization before the effect",
        sentence=call_outcome_sentence(
            call,
            CallOutcome.CANCELLED,
            "the operator cancelled the request before it started",
        ),
        operation_id=operation_id,
    )


def _host_wall_deadline(
    clock: Callable[[], OccurredAt], deadline: LocalDeadline
) -> OccurredAt:
    """Project one monotonic host deadline onto the operation log's wall clock."""

    remaining = deadline.remaining_seconds(anyio.current_time())
    if not math.isfinite(remaining):
        raise ValueError(
            "recorded_syscall_dispatcher.py:_host_wall_deadline: a host-triggered "
            "syscall requires a finite deadline"
        )
    return OccurredAt(float(clock()) + remaining)


@dataclass(frozen=True)
class _SelectedHooks:
    """The hooks one agent tool call selected, and the facts they receive."""

    pre_use: tuple[SelectedHook, ...]
    post_use: tuple[SelectedHook, ...]
    context_id: ContextId
    run_id: RunId
    step_id: StepId
    step_seq: int
    tool_name: str
    args: JsonObject


class ToolPostUseHookContractViolation(SyscallHandlerStepAbort):
    """A tool.post_use hook refused a call whose outcome is already committed."""


def no_secret_parameters(_syscall_name: str) -> tuple[str, ...]:
    """A dispatcher with no registered typed callables has no secret positions."""
    return ()


def _registered_subscription(name: str, operation_id: str) -> str | None:
    """The subscription a call registers, which holds the Allow once it takes."""

    if name != EventOperation.REGISTER.value:
        return None
    return str(registered_subscription_id(operation_id))


class RecordedSandboxSyscallDispatcher:
    """Bracket one real effect with canonical requested and terminal facts."""

    def __init__(
        self,
        *,
        goal_grants: GoalApprovalGrants,
        context_id: ContextId,
        run_id: RunId | None,
        access: ContextActorAccess,
        executor: SandboxSyscallExecutor,
        argument_normalizer: SandboxSyscallArgumentNormalizer,
        visible_tool_owner: VisibleToolOwnerResolver,
        result_authority: CallableResultAuthorityResolver,
        hook_registry: HookRegistry,
        clock: Callable[[], OccurredAt],
        origin_resolver: OperationOriginResolver,
        value_repository: PythonValueRepository,
        secret_parameters: Callable[[str], tuple[str, ...]] = no_secret_parameters,
        callable_documentation: Callable[
            [str], CallableDocumentationLike | None
        ] = no_callable_documentation,
        hook_timeout_seconds: float = HOOK_TIMEOUT_SECONDS,
        workspace_handoff: CodeWorkspaceHandoff | None = None,
    ) -> None:
        if not math.isfinite(hook_timeout_seconds) or hook_timeout_seconds <= 0:
            raise ValueError("Hook timeout must be finite and positive")
        self._goal_grants = goal_grants
        self._context_id = context_id
        self._run_id = run_id
        self._access = access
        self._executor = executor
        self._argument_normalizer = argument_normalizer
        self._visible_tool_owner = visible_tool_owner
        self._callable_result_authority = result_authority
        self._hook_registry = hook_registry
        self._clock = clock
        self._origin_resolver = origin_resolver
        self._value_repository = value_repository
        self._secret_parameters = secret_parameters
        self._callable_documentation = callable_documentation
        self._hook_timeout_seconds = hook_timeout_seconds
        self._workspace_handoff = workspace_handoff
        self._operation_locks: dict[str, anyio.Lock] = {}
        self._effect_claims: dict[tuple[str, str, str], _EffectStartClaim] = {}
        if isinstance(executor, BoundVfsSyscallExecutor):
            executor.bind_host_effect_recorder(self)

    def failing_tool(self, tool_name: str | None) -> FailingTool:
        """The visible callable `tool_name` names, as man() documents it."""
        return failing_tool(tool_name, self._callable_documentation)

    async def record_host_effect(
        self,
        executor: BoundVfsSyscallExecutor,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
    ) -> SyscallResult:
        """Commit one host-triggered effect, then return the driver's answer.

        The request and execution-started facts are the same commands a sandbox
        syscall commits. The driver then runs against that owned executing
        operation. Caller, owner, source and role checks stay in admission.
        A refusal or transport error is recorded and the original exception is
        raised again, so eager activation can still fail the Step for a
        config-shape error and omit only a live transport failure.
        """

        if not isinstance(origin, StepOperationOrigin) or origin.step_id != step_id:
            raise ValueError(
                "recorded_syscall_dispatcher.py:RecordedSandboxSyscallDispatcher."
                "record_host_effect: host-triggered syscall requires its live "
                f"Step origin; operation_id={operation_id!r} step_id={step_id!r} "
                f"origin={origin!r}"
            )
        state = self._access.resident_state(self._context_id)
        with bind_allow_once_goal(
            self._goal_grants,
            str(self._context_id),
            state.record.permission_goal_epoch,
            step=str(step_id),
        ):
            return await self._record_host_effect(
                executor,
                request,
                operation_id=operation_id,
                origin=origin,
                step_id=step_id,
                deadline=deadline,
            )

    async def _record_host_effect(
        self,
        executor: BoundVfsSyscallExecutor,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
    ) -> SyscallResult:
        sandbox_request = SandboxSyscallRequest(
            operation_id=operation_id,
            step_id=step_id,
            deadline_at=_host_wall_deadline(self._clock, deadline),
            name=request.name,
            tool_name=request.tool_name,
            invocation_key=request.invocation_key,
            tool_effect=request.tool_effect,
            arguments=request.arguments,
        )
        await self._record_request(
            sandbox_request,
            self._request_to_record(request),
            origin=origin,
        )
        context = executor.context_factory(
            request=request,
            operation_id=operation_id,
            operation_origin=origin,
            step_id=step_id,
            deadline=deadline,
        )
        remaining = deadline.remaining_seconds(anyio.current_time())
        try:
            with (
                bind_effect_deadline(remaining),
                bind_effect_barrier(lambda: self._mark_effect_started(sandbox_request)),
            ):
                called = await executor._call_effect(
                    request, context, operation_id=operation_id
                )
        except EffectBarrierRefused:
            operation = self._access.resident_state(self._context_id).operations.get(
                operation_id
            )
            if operation is not None and operation.phase is OperationPhase.SETTLED:
                recorded = self._recorded_outcome(sandbox_request)
                if isinstance(recorded, RecordedSyscallSuccess):
                    return recorded.result
            raise
        except Exception as error:
            await self._record_executed_outcome(
                sandbox_request,
                RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        error,
                        type(executor.dispatcher).__name__,
                        operation_id=operation_id,
                        tool=self.failing_tool(request.tool_name),
                    )
                ),
            )
            raise
        await self._record_executed_outcome(sandbox_request, called.outcome)
        if called.error is not None:
            raise called.error
        if called.value is not None:
            return called.value
        if isinstance(called.outcome, RecordedSyscallSuccess):
            return called.outcome.result
        raise RuntimeError(
            "recorded_syscall_dispatcher.py:RecordedSandboxSyscallDispatcher."
            "record_host_effect: host effect settled without a result or error; "
            f"operation_id={operation_id!r} name={request.name!r}"
        )

    async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
        # The admitted request already carries its caller Step. Diagnostic
        # identity stays on that field so dispatch does not require a retained Run.
        state = self._access.resident_state(self._context_id)
        with (
            bind_allow_once_goal(
                self._goal_grants,
                str(self._context_id),
                state.record.permission_goal_epoch,
                step=str(request.step_id) if self._run_id is not None else None,
                subscription=_registered_subscription(
                    str(request.name), str(request.operation_id)
                ),
            ),
            actor_caller(
                ActorCaller(
                    context_id=self._context_id,
                    step_id=request.step_id if self._run_id is not None else None,
                    operation_id=OperationId(request.operation_id),
                )
            ),
        ):
            return await self._answer(request)

    def _operation_origin(self, request: SandboxSyscallRequest) -> OperationOrigin:
        if self._run_id is not None:
            if request.code_run_origin is not None:
                raise ValueError("Run dispatch cannot use a CodeRun claim")
            return self._origin_resolver(request)
        if request.code_run_origin is None:
            raise ValueError("CodeRun dispatch requires a Host-owned claim")
        return request.code_run_origin

    async def _answer(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
        remaining = max(0.0, float(request.deadline_at) - float(self._clock()))
        # The lock is outside the deadline scope. An already-expired deadline
        # cancels that scope before its body, and the lock's cancellation
        # checkpoint would then discard the request before provider entry.
        async with self._operation_lock(request.operation_id):
            return await self._answer_locked(request, remaining)

    async def _answer_locked(
        self, request: SandboxSyscallRequest, remaining: float
    ) -> SandboxSyscallReply:
        operation = self._access.resident_state(self._context_id).operations.get(
            request.operation_id
        )
        if operation is not None and operation.phase is OperationPhase.SETTLED:
            # The deadline bounds producing an outcome. Reusing one still
            # checks the full recorded request identity in the dispatcher.
            return await self._dispatch(request)
        try:
            with bind_effect_deadline(remaining), anyio.fail_after(remaining) as scope:
                with (
                    bind_effect_deadline_scope(scope),
                    bind_step_stop_remaining(
                        lambda: float(request.deadline_at) - float(self._clock())
                    ),
                ):
                    return await self._dispatch(request)
        except TimeoutError:
            # A deadline that expires before the request is even durable proves
            # nothing ran; one that expires afterwards proves nothing about the
            # effect. The Agent must be able to tell those apart by type, so the
            # answer is the outcome itself rather than a dispatcher exception
            # the boundary would have to reclassify.
            operation = self._access.resident_state(self._context_id).operations.get(
                request.operation_id
            )
            if operation is None or operation.phase is OperationPhase.REQUEST_COMMITTED:
                return SandboxSyscallReply(
                    operation_id=request.operation_id,
                    outcome=RecordedSyscallTimedOut(
                        error=SyscallError(
                            category=SyscallErrorCategory.TIMEOUT,
                            code=SyscallErrorCode("deadline_expired_before_effect"),
                            developer=DeveloperDiagnostic(
                                summary=(
                                    "operation deadline expired before effect dispatch"
                                )
                            ),
                            agent_sentence=call_outcome_sentence(
                                self._call_label(request),
                                CallOutcome.NOT_STARTED,
                                "its deadline passed before it started",
                            ),
                            details={
                                "operation_id": str(request.operation_id),
                                "deadline_at": float(request.deadline_at),
                            },
                        )
                    ),
                )
            return SandboxSyscallReply(
                operation_id=request.operation_id,
                outcome=RecordedSyscallOutcomeUnknown(
                    error=SyscallError(
                        category=SyscallErrorCategory.TIMEOUT,
                        code=SyscallErrorCode("deadline_expired_after_dispatch"),
                        developer=DeveloperDiagnostic(
                            summary=(
                                "operation deadline expired after effect dispatch; "
                                "the effect may have run"
                            )
                        ),
                        agent_sentence=call_outcome_sentence(
                            self._call_label(request),
                            CallOutcome.OUTCOME_UNKNOWN,
                            "its deadline passed after it started and no result "
                            "was recorded",
                        ),
                        expected=True,
                        details={
                            "operation_id": str(request.operation_id),
                            "phase": operation.phase.value,
                            "deadline_at": float(request.deadline_at),
                        },
                    )
                ),
            )

    def _call_label(self, request: SyscallRequest | SandboxSyscallRequest) -> str:
        """The call named by its tool and masked arguments, for an Agent sentence."""

        return _request_call_label(
            request,
            _redaction_replacements(
                request, self._secret_parameters(str(request.name))
            ),
        )

    def _masked_arguments(self, request: SandboxSyscallRequest) -> JsonValue:
        """The call's arguments with its secrets replaced, for an Agent sentence."""

        return redact_exact_json(
            request.arguments,
            _redaction_replacements(
                request, self._secret_parameters(str(request.name))
            ),
        )

    async def record_resolved_writes(
        self,
        *,
        step_id: StepId,
        deadline_at: OccurredAt,
        writes: tuple[CapturedFileWrite, ...],
    ) -> None:
        """Land already-resolved writes carried early on this message.

        Uses the live request, execution-started and success commands under
        the capture's OperationId. The sandbox excludes early-carried writes
        from the captures it includes with its Step exit.
        """
        for capture in writes:
            await self._record_resolved_write(
                step_id=step_id, deadline_at=deadline_at, capture=capture
            )

    async def _record_resolved_write(
        self,
        *,
        step_id: StepId,
        deadline_at: OccurredAt,
        capture: CapturedFileWrite,
    ) -> None:
        request = SandboxSyscallRequest(
            operation_id=capture.operation_id,
            step_id=step_id,
            deadline_at=deadline_at,
            name=SyscallName(capture.op_name),
            tool_name=None,
            invocation_key=None,
            arguments=captured_write_arguments(capture),
        )
        canonical_request = SyscallRequest(
            name=request.name,
            result_authority=MessageAuthority.RUNTIME,
            tool_name=None,
            invocation_key=None,
            arguments=request.arguments,
        )
        origin: OperationOrigin = (
            CodeRunOperationOrigin(claim_message_id=MessageId(str(step_id)))
            if self._run_id is None
            else StepOperationOrigin(step_id=step_id)
        )
        await self._record_request(
            request,
            self._request_to_record(canonical_request),
            origin=origin,
        )
        await self._record_execution_started(request)
        await self._record_success(request, SyscallResult(value={}))

    def _operation_lock(self, operation_id: OperationId) -> anyio.Lock:
        key = str(operation_id)
        lock = self._operation_locks.get(key)
        if lock is None:
            lock = anyio.Lock()
            self._operation_locks[key] = lock
        return lock

    async def continue_pre_effect_authorizations(
        self, *, current_step_id: StepId | None = None
    ) -> None:
        """Finish granted pre-effect calls of this Run once, without replaying Python.

        Calls that belong to the Step about to run stay with that Step. A dead
        source, a newer canonical request, or a recorded denial settles the
        operation. An unanswered card stays until a later Step sees its answer.
        """

        state = self._access.resident_state(self._context_id)
        if self._run_id is None:
            return
        operation_ids: list[OperationId] = []
        for operation in state.operations.of_run(self._run_id):
            if (
                operation.phase is not OperationPhase.REQUEST_COMMITTED
                or operation.authorization is None
            ):
                continue
            if (
                current_step_id is not None
                and self._origin_step(state, operation) == current_step_id
            ):
                continue
            operation_ids.append(operation.operation_id)
        for operation_id in operation_ids:
            # Each continued call is its own call: an Allow once it takes is
            # not read by the next one, except by the subscription it registers.
            async with self._operation_lock(operation_id):
                with bind_allow_once_goal(
                    self._goal_grants,
                    str(self._context_id),
                    state.record.permission_goal_epoch,
                    subscription=_registered_subscription(
                        str(state.operations.require(operation_id).request.name),
                        str(operation_id),
                    ),
                ):
                    await self._continue_pre_effect_locked(operation_id)

    async def _continue_pre_effect_locked(self, operation_id: OperationId) -> None:
        state = self._access.resident_state(self._context_id)
        operation = state.operations.get(operation_id)
        if (
            operation is None
            or operation.phase is not OperationPhase.REQUEST_COMMITTED
            or operation.authorization is None
        ):
            return
        if not resume_allowed(state, operation):
            await self._settle_pre_effect(
                operation,
                cancelled=True,
                error=_authorization_policy_error(
                    code="authorization_source_not_live",
                    summary=(
                        "Authorization wait cannot continue because its source "
                        "is no longer live"
                    ),
                    sentence=call_outcome_sentence(
                        self._call_label(operation.request),
                        CallOutcome.NOT_STARTED,
                        "its authorization can no longer continue",
                    ),
                    operation_id=operation.operation_id,
                ),
            )
            return
        verdict = approval_verdict(state, operation)
        if verdict in {
            AuthorizationVerdict.DENIED,
            AuthorizationVerdict.KEPT_BLOCKED,
            AuthorizationVerdict.CANCELLED,
        }:
            cancelled = verdict is AuthorizationVerdict.CANCELLED
            action = "cancelled" if cancelled else "denied"
            await self._settle_pre_effect(
                operation,
                cancelled=cancelled,
                error=_authorization_policy_error(
                    code="authorization_cancelled"
                    if cancelled
                    else "authorization_kept_blocked"
                    if verdict is AuthorizationVerdict.KEPT_BLOCKED
                    else "authorization_denied",
                    summary=(
                        f"The operator {action} this request before the effect started"
                    ),
                    sentence=call_outcome_sentence(
                        self._call_label(operation.request),
                        CallOutcome.CANCELLED if cancelled else CallOutcome.REFUSED,
                        f"the operator {action} the request before it started",
                    ),
                    operation_id=operation.operation_id,
                ),
            )
            return
        if verdict is not AuthorizationVerdict.GRANTED:
            return
        if self._finished_caller_cannot_resume(state, operation):
            # The approval still stands for a later complete call. This handle
            # slice must not open or truncate the path: its caller is gone.
            self._restore_granted_sandbox_entries(state, operation, later=True)
            await self._settle_pre_effect(
                operation,
                cancelled=True,
                error=_authorization_policy_error(
                    code="authorization_source_not_live",
                    summary=(
                        "The caller Step ended before this file handle could "
                        "be used, so the call did not run"
                    ),
                    sentence=call_outcome_sentence(
                        self._call_label(operation.request),
                        CallOutcome.NOT_STARTED,
                        "its authorization can no longer continue",
                    ),
                    operation_id=operation.operation_id,
                ),
            )
            return
        authorization = operation.authorization
        if authorization.state is OperationAuthorizationState.AWAITING:
            await note_authorization(
                lambda command: self._access.submit(
                    self._context_id,
                    command,
                    deadline=LocalDeadline(
                        anyio.current_time() + _AUTHORIZATION_COMMAND_BUDGET_SECONDS
                    ),
                ),
                operation=operation,
                state=OperationAuthorizationState.GRANTED,
                request_message_ids=authorization.request_message_ids,
                goal_epoch=authorization.goal_epoch,
                occurred_at=self._clock(),
            )
            state = self._access.resident_state(self._context_id)
            operation = state.operations.require(operation_id)
            if operation.phase is not OperationPhase.REQUEST_COMMITTED:
                return
        self._restore_granted_sandbox_entries(state, operation)
        step_id = self._origin_step(state, operation)
        if step_id is None:
            await self._settle_pre_effect(
                operation,
                cancelled=True,
                error=_authorization_policy_error(
                    code="authorization_source_not_live",
                    summary="Authorization wait has no live Step that can continue it",
                    sentence=call_outcome_sentence(
                        self._call_label(operation.request),
                        CallOutcome.NOT_STARTED,
                        "its authorization can no longer continue",
                    ),
                    operation_id=operation.operation_id,
                ),
            )
            return
        wall_deadline, effect_deadline, clock_budget = self._resume_deadlines(operation)
        arguments = operation.request.arguments
        if operation.request.name != MODEL_INFER_SYSCALL:
            arguments = resolve_json_value(arguments, repository=self._value_repository)
        request = SandboxSyscallRequest(
            operation_id=operation.operation_id,
            step_id=step_id,
            deadline_at=wall_deadline,
            name=operation.request.name,
            tool_name=operation.request.tool_name,
            invocation_key=operation.request.invocation_key,
            tool_effect=operation.request.tool_effect,
            arguments=arguments,
        )
        canonical = operation.request.model_copy(update={"arguments": arguments})
        with bind_effect_deadline(clock_budget):
            await self._run_recorded_effect(
                request,
                canonical,
                origin=operation.origin,
                selected_hooks=None,
                step_id=step_id,
                effect_deadline=effect_deadline,
            )

    def _finished_caller_cannot_resume(
        self, state: ContextState, operation: OperationRecord
    ) -> bool:
        """A handle slice whose caller Step has already ended.

        A complete Host effect still resumes. Opening, reading, or writing a
        Python file handle does not: the descriptor and the unsent bytes died
        with that Step.
        """

        if not caller_bound_handle_operation(operation):
            return False
        step_id = self._origin_step(state, operation)
        if step_id is None:
            return True
        try:
            step = state.step(step_id)
        except (LookupError, ValueError):
            return True
        return step.terminal is not None

    def _origin_step(
        self, state: ContextState, operation: OperationRecord
    ) -> StepId | None:
        try:
            return state.operations.origin_step_id(operation)
        except (LookupError, TypeError, ValueError):
            origin = operation.origin
            if isinstance(origin, StepOperationOrigin):
                return origin.step_id
            return None

    def _resume_deadlines(
        self, operation: OperationRecord
    ) -> tuple[OccurredAt, LocalDeadline, float]:
        """Fresh command budget. The effect keeps its original budget, or stays idle."""

        if operation.deadline_at is None:
            budget = _AUTHORIZATION_COMMAND_BUDGET_SECONDS
            return (
                OccurredAt(float(self._clock()) + budget),
                LocalDeadline.idle_only(),
                budget,
            )
        budget = max(0.0, float(operation.deadline_at) - float(operation.requested_at))
        command_budget = budget if budget > 0 else _AUTHORIZATION_COMMAND_BUDGET_SECONDS
        return (
            OccurredAt(float(self._clock()) + command_budget),
            LocalDeadline(anyio.current_time() + budget),
            command_budget,
        )

    def _restore_granted_sandbox_entries(
        self, state: ContextState, operation: OperationRecord, *, later: bool = False
    ) -> None:
        """Restore this goal's sandbox grant from the recorded card.

        Domain grants are already durable rules. An Allow once answer admits
        the resumed call and spends its card; a task answer holds for the
        goal. A resumed call reads them from the card instead of asking
        again. ``later`` keeps an Allow once for the next call when this one
        cannot continue. The entries cannot authorize an account.
        """

        authorization = operation.authorization
        communication = getattr(state, "communication", None)
        if authorization is None or communication is None:
            return
        once: list[AlwaysAllowEntry] = []
        spent: list[str] = []
        task: list[AlwaysAllowEntry] = []
        for message_id in authorization.request_message_ids:
            posted = message_by_id(communication, message_id)
            if posted is None or not isinstance(
                posted.content, InteractionRequestContent
            ):
                continue
            body = posted.content.request
            if not isinstance(body, ApprovalRequest) or not body.always_allow:
                continue
            response = interaction_response_for(communication, message_id)
            answer = (
                response.content.response
                if response is not None
                and isinstance(response.content, InteractionResponseContent)
                and isinstance(response.content.response, ApprovalResponse)
                else None
            )
            if answer is None:
                if authorization.state is OperationAuthorizationState.GRANTED:
                    once.extend(body.always_allow)
                continue
            if answer.decision is ApprovalDecision.DENY:
                continue
            entries = body.sandbox_entries_for(answer)
            if later:
                record_answer_grants(
                    self._goal_grants,
                    str(self._context_id),
                    body.goal_epoch,
                    message_id=str(message_id),
                    once=answer.decision is ApprovalDecision.APPROVE,
                    entries=entries,
                )
                continue
            if answer.decision is ApprovalDecision.APPROVE:
                once.extend(entries)
                spent.append(str(message_id))
            else:
                task.extend(entries)
        note_allow_once(tuple(dict.fromkeys(once)), spent=tuple(spent))
        note_task_grants(tuple(dict.fromkeys(task)))

    async def _settle_pre_effect(
        self,
        operation: OperationRecord,
        *,
        cancelled: bool,
        error: SyscallError,
    ) -> None:
        state = self._access.resident_state(self._context_id)
        current = state.operations.get(operation.operation_id)
        if current is None or current.phase is not OperationPhase.REQUEST_COMMITTED:
            return
        step_id = self._origin_step(state, current)
        redacted = _redact_syscall_error(
            error, current.request, self._secret_parameters(str(current.request.name))
        )
        if step_id is None:
            await self._submit_pre_effect_terminal(
                current, cancelled=cancelled, error=redacted
            )
            return
        request = SandboxSyscallRequest(
            operation_id=current.operation_id,
            step_id=step_id,
            deadline_at=OccurredAt(
                float(self._clock()) + _AUTHORIZATION_COMMAND_BUDGET_SECONDS
            ),
            name=current.request.name,
            tool_name=current.request.tool_name,
            invocation_key=current.request.invocation_key,
            tool_effect=current.request.tool_effect,
            arguments=current.request.arguments,
        )
        if cancelled:
            await self._record_not_started_terminal(
                request,
                command_name=RECORD_SYSCALL_CANCELLED,
                payload=RecordSyscallCancelled(
                    operation_id=request.operation_id,
                    error=redacted,
                    message_id=derive_message_id(
                        derive_syscall_command_id(request.operation_id, "cancelled"), 0
                    ),
                    occurred_at=self._clock(),
                ),
                suffix="cancelled",
            )
            return
        await self._record_failure(request, redacted)

    async def _submit_pre_effect_terminal(
        self,
        operation: OperationRecord,
        *,
        cancelled: bool,
        error: SyscallError,
    ) -> None:
        suffix = "cancelled" if cancelled else "failure"
        command_id = derive_syscall_command_id(operation.operation_id, suffix)
        message_id = derive_message_id(command_id, 0)
        occurred_at = self._clock()
        if cancelled:
            payload: RecordSyscallCancelled | RecordSyscallFailure = (
                RecordSyscallCancelled(
                    operation_id=operation.operation_id,
                    error=error,
                    message_id=message_id,
                    occurred_at=occurred_at,
                )
            )
            command_name = RECORD_SYSCALL_CANCELLED
        else:
            payload = RecordSyscallFailure(
                operation_id=operation.operation_id,
                error=error,
                message_id=message_id,
                occurred_at=occurred_at,
            )
            command_name = RECORD_SYSCALL_FAILURE
        await self._access.submit(
            self._context_id,
            Command(
                command_id=command_id,
                name=command_name,
                data=payload,
            ),
            deadline=LocalDeadline(
                anyio.current_time() + _AUTHORIZATION_COMMAND_BUDGET_SECONDS
            ),
        )

    async def _dispatch(
        self,
        request: SandboxSyscallRequest,
    ) -> SandboxSyscallReply:
        return await self._dispatch_locked(request)

    async def _dispatch_locked(
        self,
        request: SandboxSyscallRequest,
    ) -> SandboxSyscallReply:
        existing = self._access.resident_state(self._context_id).operations.get(
            request.operation_id
        )
        canonical_boundary_request = await self._argument_normalizer.normalize(
            request,
            admit=existing is None,
        )
        canonical_request = SyscallRequest(
            name=canonical_boundary_request.name,
            result_authority=self._result_authority(
                canonical_boundary_request.tool_name
            ),
            tool_name=canonical_boundary_request.tool_name,
            invocation_key=canonical_boundary_request.invocation_key,
            tool_effect=canonical_boundary_request.tool_effect,
            arguments=canonical_boundary_request.arguments,
        )
        origin = self._operation_origin(request)
        request = canonical_boundary_request
        to_record = self._request_to_record(canonical_request)
        if existing is not None:
            if (
                existing.context_id != self._context_id
                or existing.run_id != self._run_id
                or existing.origin != origin
                or existing.request != to_record
            ):
                raise ValueError(
                    "RecordedSandboxSyscallDispatcher: OperationId "
                    "identity mismatch; "
                    f"operation_id={request.operation_id!r} "
                    f"expected_run_id={existing.run_id!r} "
                    f"actual_run_id={self._run_id!r} "
                    f"expected_origin={existing.origin!r} "
                    f"actual_origin={origin!r}"
                )
            if existing.phase is OperationPhase.EXECUTING:
                # The receipt belongs to the task that entered. Returning it
                # does not cross the barrier again. Another task or dispatcher
                # has nothing to reuse and must not call the provider.
                if request.name in CONTEXT_CREATION_OPERATIONS:
                    receipt = self._owned_creation_receipt(request.operation_id)
                    if receipt is not None:
                        return self._sandbox_reply(request, receipt)
                return self._unknown_effect_reply(request, existing.phase)
            if existing.phase is OperationPhase.REQUEST_COMMITTED:
                if request.name in CONTEXT_CREATION_OPERATIONS:
                    # A creation that has not started may be waiting for its
                    # permissions. A second delivery prepares it again and
                    # the provider barrier lets only one of them enter.
                    return await self._start_context_creation_effect(
                        request,
                        canonical_request,
                        origin=origin,
                        selected_hooks=None,
                    )
                # A request that already exists was not started by this call.
                # Duplicate delivery must not run it. Pre-effect continuation
                # uses the authorization resume path, not this entry.
                return self._unknown_effect_reply(request, existing.phase)
            return self._sandbox_reply(request, self._recorded_outcome(request))
        # Selection happens before the first fact is committed so that a
        # malformed tool call fails without stranding the operation non-terminal.
        selected_hooks = self._select_hooks(request)
        await self._record_request(
            request,
            to_record,
            origin=origin,
        )
        if request.name in CONTEXT_CREATION_OPERATIONS:
            return await self._start_context_creation_effect(
                request,
                canonical_request,
                origin=origin,
                selected_hooks=selected_hooks,
            )
        return await self._run_recorded_effect(
            request,
            canonical_request,
            origin=origin,
            selected_hooks=selected_hooks,
            step_id=request.step_id,
        )

    async def _start_context_creation_effect(
        self,
        request: SandboxSyscallRequest,
        canonical_request: SyscallRequest,
        *,
        origin: OperationOrigin,
        selected_hooks: _SelectedHooks | None,
    ) -> SandboxSyscallReply:
        """Run a creation and keep its receipt for this task.

        The creation becomes EXECUTING only at the provider barrier, after its
        prepared permissions pass, so a wait for an approval stays a pre-effect
        wait. The barrier admits one EXECUTING transition, so a duplicate
        delivery cannot enter the provider a second time. The receipt is stored
        only for the task that entered.
        """

        reply: SandboxSyscallReply | None = None
        try:
            reply = await self._run_recorded_effect(
                request,
                canonical_request,
                origin=origin,
                selected_hooks=selected_hooks,
                step_id=request.step_id,
            )
            return reply
        finally:
            self._remember_creation_receipt(request, reply)

    async def _run_recorded_effect(
        self,
        request: SandboxSyscallRequest,
        canonical_request: SyscallRequest,
        *,
        origin: OperationOrigin,
        selected_hooks: _SelectedHooks | None,
        step_id: StepId,
        effect_deadline: LocalDeadline | None = None,
    ) -> SandboxSyscallReply:
        """Run one already-requested call. The provider mark happens at entry."""

        try:
            return await self._run_recorded_effect_body(
                request,
                canonical_request,
                origin=origin,
                selected_hooks=selected_hooks,
                step_id=step_id,
                effect_deadline=effect_deadline,
            )
        finally:
            self._drop_owned_preclaim(request.operation_id)

    async def _run_recorded_effect_body(
        self,
        request: SandboxSyscallRequest,
        canonical_request: SyscallRequest,
        *,
        origin: OperationOrigin,
        selected_hooks: _SelectedHooks | None,
        step_id: StepId,
        effect_deadline: LocalDeadline | None = None,
    ) -> SandboxSyscallReply:
        if request.name == TOOL_OUTCOME_SYSCALL:
            try:
                await self._claim_effect_start(request)
            except EffectBarrierRefused:
                return self._unknown_effect_reply(request, OperationPhase.EXECUTING)
        if selected_hooks is not None:
            refusal = await self._run_pre_use_hooks(request, selected_hooks)
            if refusal is not None:
                await self._record_failure(
                    request, _refusal_error(refusal, call=self._call_label(request))
                )
                return self._sandbox_reply(request, self._recorded_outcome(request))
        deadline = (
            effect_deadline
            if effect_deadline is not None
            else self._local_deadline(request.deadline_at)
        )
        try:
            with bind_effect_barrier(lambda: self._mark_effect_started(request)):
                # VFS marks provider entry after permission checks. An executor
                # that is itself the provider must cross the barrier first, so
                # a result, a crash, or a deadline is an executing effect.
                if request.name == WORKSPACE_HANDOFF_SYSCALL or not isinstance(
                    self._executor, BoundVfsSyscallExecutor
                ):
                    await self._mark_effect_started(request)
                outcome = await self._terminal_outcome(
                    canonical_request,
                    operation_id=request.operation_id,
                    origin=origin,
                    step_id=step_id,
                    deadline=deadline,
                    step_index=self._optional_step_index(request),
                )
        except EffectBarrierRefused:
            operation = self._access.resident_state(self._context_id).operations.get(
                request.operation_id
            )
            if operation is not None and operation.phase is OperationPhase.SETTLED:
                return self._sandbox_reply(request, self._recorded_outcome(request))
            phase = (
                operation.phase if operation is not None else OperationPhase.EXECUTING
            )
            return self._unknown_effect_reply(request, phase)
        except Exception as error:
            await self._record_escaped_effect(request, error)
        else:
            if request.name in CONTEXT_CREATION_OPERATIONS and isinstance(
                outcome, RecordedSyscallSuccess
            ):
                # The operation stays pending for goal completion. The caller
                # keeps this task's receipt after the claim is released.
                # Rebuilding it must not call the provider.
                reply = self._sandbox_reply(request, outcome)
                if selected_hooks is not None:
                    await self._run_post_use_hooks(
                        request, selected_hooks, outcome, reply
                    )
                return reply
            await self._record_executed_outcome(request, outcome)
        recorded = self._recorded_outcome(request)
        reply = self._sandbox_reply(request, recorded)
        if selected_hooks is not None:
            await self._run_post_use_hooks(request, selected_hooks, recorded, reply)
        return reply

    def _effect_claim_key(self, operation_id: OperationId) -> tuple[str, str, str]:
        return (str(self._context_id), str(self._run_id), str(operation_id))

    def _owned_claim(self, operation_id: OperationId) -> _EffectStartClaim | None:
        claim = self._effect_claims.get(self._effect_claim_key(operation_id))
        # anyio.get_current_task() returns a new info object on each call.
        # Equality uses the task id. Identity does not.
        if claim is None or claim.owner != anyio.get_current_task():
            return None
        return claim

    def _owned_creation_receipt(
        self, operation_id: OperationId
    ) -> RecordedSyscallSuccess | None:
        claim = self._owned_claim(operation_id)
        if claim is None:
            return None
        return claim.receipt

    def _drop_owned_preclaim(self, operation_id: OperationId) -> None:
        """Drop this task's unused pass. A stored receipt stays put."""

        claim = self._owned_claim(operation_id)
        if claim is None or claim.receipt is not None:
            return
        del self._effect_claims[self._effect_claim_key(operation_id)]

    def _take_owned_preclaim(
        self, operation_id: OperationId
    ) -> _EffectStartClaim | None:
        claim = self._owned_claim(operation_id)
        if claim is None or claim.receipt is not None:
            return None
        del self._effect_claims[self._effect_claim_key(operation_id)]
        return claim

    def _remember_creation_receipt(
        self,
        request: SandboxSyscallRequest,
        reply: SandboxSyscallReply | None,
    ) -> None:
        if (
            reply is None
            or request.name not in CONTEXT_CREATION_OPERATIONS
            or not isinstance(reply.outcome, RecordedSyscallSuccess)
        ):
            return
        operation = self._access.resident_state(self._context_id).operations.get(
            request.operation_id
        )
        if operation is None or operation.phase is not OperationPhase.EXECUTING:
            return
        self._effect_claims[self._effect_claim_key(request.operation_id)] = (
            _EffectStartClaim(
                owner=anyio.get_current_task(),
                goal_epoch=self._access.resident_state(
                    self._context_id
                ).record.permission_goal_epoch,
                receipt=reply.outcome,
            )
        )

    def _require_effect_source(
        self,
        request: SandboxSyscallRequest,
        *,
        expected_phase: OperationPhase,
        claimed_epoch: int | None,
    ) -> None:
        """Refuse a provider entry whose operation, goal, or run is not current."""

        state = self._access.resident_state(self._context_id)
        record = state.record
        operation = state.operations.get(request.operation_id)
        origin = self._operation_origin(request)
        epoch_changed = (
            claimed_epoch is not None and record.permission_goal_epoch != claimed_epoch
        )
        if (
            operation is None
            or operation.phase is not expected_phase
            or operation.context_id != self._context_id
            or operation.run_id != self._run_id
            or operation.origin != origin
            or record.lifecycle is not ContextLifecycle.OPEN
            or record.paused
            or (self._run_id is not None and record.goal_outcome is not None)
            or epoch_changed
        ):
            raise EffectBarrierRefused(
                "Effect start requires the current operation source"
            )
        if isinstance(origin, CodeRunOperationOrigin):
            claim = state.code_runs.active
            if (
                claim is None
                or claim.claim_id != origin.claim_message_id
                or claim.context_id != self._context_id
                or claim.goal_revision != state.code_runs.goal_revision.value
            ):
                raise EffectBarrierRefused(
                    "Effect start requires the current CodeRun claim"
                )
            return
        if self._run_id is None:
            raise EffectBarrierRefused("Effect start requires Run authority")
        try:
            run = state.run(self._run_id)
        except ValueError:
            return
        if (
            run.pause_requested
            or run.cancellation_mode is not None
            or run.cancellation_reason is not None
            or run.error is not None
            or run.permission_goal_epoch != record.permission_goal_epoch
        ):
            raise EffectBarrierRefused("Effect start requires the current run source")

    async def _claim_effect_start(self, request: SandboxSyscallRequest) -> None:
        """Record one new EXECUTING transition and hold a single unused pass.

        A second transition is refused by the operation lifecycle. Holding the
        pass is not itself admission, and the pass cannot be inherited.
        """

        self._require_effect_source(
            request,
            expected_phase=OperationPhase.REQUEST_COMMITTED,
            claimed_epoch=None,
        )
        await self._commit_effect_start(request)
        epoch = self._access.resident_state(
            self._context_id
        ).record.permission_goal_epoch
        self._effect_claims[self._effect_claim_key(request.operation_id)] = (
            _EffectStartClaim(owner=anyio.get_current_task(), goal_epoch=epoch)
        )

    async def _commit_effect_start(self, request: SandboxSyscallRequest) -> None:
        try:
            await self._record_execution_started(request, attempt=str(uuid4()))
        except (ContextCommandRefused, ValueError) as error:
            raise EffectBarrierRefused(str(error)) from error

    async def _mark_effect_started(self, request: SandboxSyscallRequest) -> None:
        """Cross the provider barrier once, after the current source is checked.

        A pass this task claimed is consumed here. It is not reused, and it
        does not skip the authority check. A missing pass commits EXECUTING
        only while the operation is still the unstarted request.
        """

        claim = self._take_owned_preclaim(request.operation_id)
        if claim is not None:
            self._require_effect_source(
                request,
                expected_phase=OperationPhase.EXECUTING,
                claimed_epoch=claim.goal_epoch,
            )
            return
        self._require_effect_source(
            request,
            expected_phase=OperationPhase.REQUEST_COMMITTED,
            claimed_epoch=None,
        )
        await self._commit_effect_start(request)

    def _unknown_effect_reply(
        self, request: SandboxSyscallRequest, phase: OperationPhase
    ) -> SandboxSyscallReply:
        return SandboxSyscallReply(
            operation_id=request.operation_id,
            outcome=RecordedSyscallOutcomeUnknown(
                error=SyscallError(
                    category=SyscallErrorCategory.EXTERNAL,
                    code=SyscallErrorCode("effect_outcome_lost_with_owner"),
                    developer=DeveloperDiagnostic(
                        summary=(
                            "effect outcome is unknown after ownership loss; "
                            "a repeat may apply the effect twice"
                        )
                    ),
                    agent_sentence=call_outcome_sentence(
                        self._call_label(request),
                        CallOutcome.OUTCOME_UNKNOWN,
                        "its owner was lost before a result was recorded",
                    ),
                    details={
                        "operation_id": str(request.operation_id),
                        "step_id": str(request.step_id),
                        "phase": phase.value,
                    },
                )
            ),
        )

    async def _record_escaped_effect(
        self, request: SandboxSyscallRequest, error: Exception
    ) -> None:
        operation = self._access.resident_state(self._context_id).operations.get(
            request.operation_id
        )
        if operation is not None and operation.phase is OperationPhase.EXECUTING:
            await self._record_outcome_unknown(
                request,
                _untrusted_terminal_error(
                    error,
                    tool_name=request.tool_name,
                    arguments=self._masked_arguments(request),
                ),
            )
            return
        if isinstance(error, PermissionCancelledError):
            await self._record_executed_outcome(
                request,
                RecordedSyscallCancelled(
                    error=cancelled_authorization_error(
                        error,
                        operation_id=request.operation_id,
                        call=self._call_label(request),
                    )
                ),
            )
            return
        await self._record_failure(
            request,
            normalize_vfs_error(
                error,
                "RecordedSandboxSyscallDispatcher",
                operation_id=request.operation_id,
                tool=self.failing_tool(request.tool_name),
            ),
        )

    async def _terminal_outcome(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
        step_index: int | None,
    ) -> RecordedSyscallOutcome:
        """Produce the terminal fact one canonical request settles on.

        The tool-outcome boundary is not an external effect: its terminal is
        the outcome the tool already produced, which the request itself carries.
        Sending it to an executor would ask something else to decide what a
        tool returned.
        """

        if request.name == TOOL_OUTCOME_SYSCALL:
            return _reported_tool_outcome(request)
        if request.name == WORKSPACE_HANDOFF_SYSCALL:
            claim = self._access.resident_state(self._context_id).code_runs.active
            if (
                self._workspace_handoff is None
                or not isinstance(origin, CodeRunOperationOrigin)
                or claim is None
                or claim.claim_id != origin.claim_message_id
            ):
                raise PermissionError(
                    "Workspace handoff requires a current CodeRun claim"
                )
            handoff = WorkspaceHandoffArguments.model_validate(request.arguments)
            message_id = await self._workspace_handoff(
                claim=claim,
                operation_id=operation_id,
                workspace_context_id=handoff.workspace_context_id,
                instruction=handoff.instruction,
            )
            return RecordedSyscallSuccess(result=SyscallResult(value=str(message_id)))
        return await self._executor.execute(
            request,
            operation_id=operation_id,
            origin=origin,
            step_id=step_id,
            deadline=deadline,
            step_index=step_index,
        )

    def _recorded_outcome(
        self,
        request: SandboxSyscallRequest,
    ) -> RecordedSyscallOutcome:
        return lookup_recorded_outcome(
            self._access.resident_state(self._context_id).operations,
            request.operation_id,
        )

    def _select_hooks(
        self,
        request: SandboxSyscallRequest,
    ) -> _SelectedHooks | None:
        # The boundary reports a use that already happened: a pre-use verdict
        # would arrive after the effect and a post-use one would run a second
        # time for the same call.
        if request.name == TOOL_OUTCOME_SYSCALL:
            return None
        tool_name = request.tool_name
        if tool_name is None:
            return None
        pre_use = self._hook_registry.hooks_for(HookPhase.TOOL_PRE_USE, tool_name)
        post_use = self._hook_registry.hooks_for(HookPhase.TOOL_POST_USE, tool_name)
        if not pre_use and not post_use:
            return None
        if self._run_id is None:
            raise ValueError("This tool's hooks require Run authority")
        return _SelectedHooks(
            pre_use=pre_use,
            post_use=post_use,
            context_id=self._context_id,
            run_id=self._run_id,
            step_id=self._originating_step(request),
            step_seq=self._step_index(request),
            tool_name=tool_name,
            args=_hook_arguments(request),
        )

    def _optional_step_index(self, request: SandboxSyscallRequest) -> int | None:
        try:
            return self._step_index(request)
        except (TypeError, ValueError):
            return None

    def _originating_step(self, request: SandboxSyscallRequest) -> StepId:
        state = self._access.resident_state(self._context_id)
        origin = self._operation_origin(request)
        if isinstance(origin, StepOperationOrigin):
            step_id = origin.step_id
        elif isinstance(origin, CodeOperationOrigin):
            parent = state.operations.require(origin.code_operation_id)
            if (parent.context_id, parent.run_id) != (self._context_id, self._run_id):
                raise ValueError("Code operation belongs to another Context/Run")
            step_id = state.operations.origin_step_id(parent)
            if step_id is None:
                raise ValueError("Run syscall Code operation has no originating Step")
        else:
            raise ValueError("Run syscall requires a Step or its actual Code operation")
        step = state.step(step_id)
        if (step.context_id, step.run_id) != (self._context_id, self._run_id):
            raise ValueError("Syscall Step belongs to another Context/Run")
        return step_id

    def _step_index(self, request: SandboxSyscallRequest) -> int:
        state = self._access.resident_state(self._context_id)
        return int(state.step(self._originating_step(request)).seq)

    async def _run_hook(
        self,
        request: SandboxSyscallRequest,
        entry: SelectedHook,
        hook_input: HookInput,
    ) -> HookResult:
        try:
            with anyio.move_on_after(self._hook_timeout_seconds) as scope:
                result = await entry.hook.run(hook_input)
        except Exception as error:
            _record_hook_error(
                request,
                entry,
                hook_input,
                reason="exception",
                exception_type=type(error).__name__,
            )
            return HookResult()
        if scope.cancel_called:
            _record_hook_error(
                request, entry, hook_input, reason="timeout", exception_type=None
            )
            return HookResult()
        return result

    async def _run_pre_use_hooks(
        self,
        request: SandboxSyscallRequest,
        selected: _SelectedHooks,
    ) -> HookRefusal | None:
        if not selected.pre_use:
            return None
        hook_input = ToolPreUseHookInput(
            phase=HookPhase.TOOL_PRE_USE,
            context_id=selected.context_id,
            run_id=selected.run_id,
            step_id=selected.step_id,
            step_seq=selected.step_seq,
            tool_name=selected.tool_name,
            args=selected.args,
        )
        for entry in selected.pre_use:
            result = await self._run_hook(request, entry, hook_input)
            if result.refusal is not None:
                return result.refusal
        return None

    async def _run_post_use_hooks(
        self,
        request: SandboxSyscallRequest,
        selected: _SelectedHooks,
        recorded: RecordedSyscallOutcome,
        reply: SandboxSyscallReply,
    ) -> None:
        if not selected.post_use:
            return
        succeeded = isinstance(recorded, RecordedSyscallSuccess)
        hook_input = ToolPostUseHookInput(
            phase=HookPhase.TOOL_POST_USE,
            context_id=selected.context_id,
            run_id=selected.run_id,
            step_id=selected.step_id,
            step_seq=selected.step_seq,
            tool_name=selected.tool_name,
            ok=succeeded,
            result=(
                recorded.result.model_dump(mode="json")
                if isinstance(recorded, RecordedSyscallSuccess)
                else recorded.error.model_dump(mode="json")
            ),
        )
        for entry in selected.post_use:
            result = await self._run_hook(request, entry, hook_input)
            refusal = result.refusal
            if refusal is None:
                continue
            raise ToolPostUseHookContractViolation(
                "RecordedSandboxSyscallDispatcher._run_post_use_hooks: a "
                "tool.post_use hook refused a call whose outcome is already "
                "committed; a post-use verdict cannot change it; "
                f"plugin={entry.plugin!r} hook={entry.hook.name!r} "
                f"tool_name={selected.tool_name!r} "
                f"operation_id={request.operation_id!r} "
                f"recorded_ok={succeeded!r} "
                f"refusal_code={str(refusal.code)!r} "
                f"refusal_summary={refusal.summary!r}",
                reply=reply,
            )

    async def _record_request(
        self,
        request: SandboxSyscallRequest,
        canonical_request: SyscallRequest,
        *,
        origin: OperationOrigin,
    ) -> None:
        command_id = derive_syscall_command_id(request.operation_id, "request")
        await self._access.submit(
            self._context_id,
            Command(
                command_id=command_id,
                name=RECORD_SYSCALL_REQUEST,
                data=RecordSyscallRequest(
                    operation_id=request.operation_id,
                    context_id=self._context_id,
                    run_id=self._run_id,
                    origin=origin,
                    request=canonical_request,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._clock(),
                    deadline_at=request.deadline_at,
                    host_handle_source_operation_id=None,
                ),
            ),
            deadline=self._local_deadline(request.deadline_at),
        )

    async def _record_execution_started(
        self,
        request: SandboxSyscallRequest,
        *,
        attempt: str | None = None,
    ) -> None:
        stage = (
            "execution-started" if attempt is None else f"execution-started:{attempt}"
        )
        command_id = derive_syscall_command_id(request.operation_id, stage)
        await self._access.submit(
            self._context_id,
            Command(
                command_id=command_id,
                name=RECORD_SYSCALL_EXECUTION_STARTED,
                data=RecordSyscallExecutionStarted(
                    operation_id=request.operation_id,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._clock(),
                ),
            ),
            deadline=self._local_deadline(request.deadline_at),
        )

    async def _record_success(
        self,
        request: SandboxSyscallRequest,
        result: SyscallResult,
    ) -> None:
        operation_id = request.operation_id
        command_id = derive_syscall_command_id(operation_id, "success")
        result = self._result_to_record(result, request)
        await self._access.submit(
            self._context_id,
            Command(
                command_id=command_id,
                name=RECORD_SYSCALL_SUCCESS,
                data=RecordSyscallSuccess(
                    operation_id=operation_id,
                    result=result,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._clock(),
                ),
            ),
            deadline=self._local_deadline(request.deadline_at),
        )

    async def _record_failure(
        self,
        request: SandboxSyscallRequest,
        recorded_error: SyscallError,
    ) -> None:
        operation_id = request.operation_id
        command_id = derive_syscall_command_id(operation_id, "failure")
        recorded_error = _redact_syscall_error(
            recorded_error, request, self._secret_parameters(str(request.name))
        )
        await self._access.submit(
            self._context_id,
            Command(
                command_id=command_id,
                name=RECORD_SYSCALL_FAILURE,
                data=RecordSyscallFailure(
                    operation_id=operation_id,
                    error=recorded_error,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._clock(),
                ),
            ),
            deadline=self._local_deadline(request.deadline_at),
        )

    async def _record_executed_outcome(
        self,
        request: SandboxSyscallRequest,
        outcome: RecordedSyscallOutcome,
    ) -> None:
        """Commit exactly the terminal fact the executor reported."""
        if isinstance(outcome, RecordedSyscallCancelled):
            operation = self._access.resident_state(self._context_id).operations.get(
                request.operation_id
            )
            if operation is not None and operation.phase is OperationPhase.EXECUTING:
                # A started effect stays unknown. Only an operator decision is
                # stated as a cancellation; a wait that ended with its Step
                # leaves the request pending.
                if outcome.error.code == AUTHORIZATION_WAIT_DEFERRED:
                    error = _authorization_policy_error(
                        code="authorization_wait_ended_after_effect_started",
                        summary=(
                            "The Step ended while a started effect waited for "
                            "authorization"
                        ),
                        sentence=call_outcome_sentence(
                            self._call_label(request),
                            CallOutcome.OUTCOME_UNKNOWN,
                            "it had started when its Step ended while it waited "
                            "for approval; the request is still pending",
                        ),
                        operation_id=request.operation_id,
                    )
                else:
                    error = _authorization_policy_error(
                        code="authorization_cancelled_after_effect_started",
                        summary="Authorization was cancelled after the effect started",
                        sentence=call_outcome_sentence(
                            self._call_label(request),
                            CallOutcome.OUTCOME_UNKNOWN,
                            "it started before its authorization was cancelled",
                        ),
                        operation_id=request.operation_id,
                    )
                await self._record_outcome_unknown(request, error)
                return
        if isinstance(outcome, RecordedSyscallSuccess):
            await self._record_success(request, outcome.result)
            return
        if isinstance(outcome, RecordedSyscallFailure):
            await self._record_failure(request, outcome.error)
            return
        if isinstance(outcome, RecordedSyscallOutcomeUnknown):
            await self._record_outcome_unknown(request, outcome.error)
            return
        if isinstance(outcome, RecordedSyscallTimedOut):
            await self._record_not_started_terminal(
                request,
                command_name=RECORD_SYSCALL_TIMED_OUT,
                payload=RecordSyscallTimedOut(
                    operation_id=request.operation_id,
                    error=outcome.error,
                    message_id=derive_message_id(
                        derive_syscall_command_id(request.operation_id, "timed-out"), 0
                    ),
                    occurred_at=self._clock(),
                ),
                suffix="timed-out",
            )
            return
        await self._record_not_started_terminal(
            request,
            command_name=RECORD_SYSCALL_CANCELLED,
            payload=RecordSyscallCancelled(
                operation_id=request.operation_id,
                error=outcome.error,
                message_id=derive_message_id(
                    derive_syscall_command_id(request.operation_id, "cancelled"), 0
                ),
                occurred_at=self._clock(),
            ),
            suffix="cancelled",
        )

    async def _record_outcome_unknown(
        self,
        request: SandboxSyscallRequest,
        recorded_error: SyscallError,
    ) -> None:
        command_id = derive_syscall_command_id(request.operation_id, "outcome-unknown")
        recorded_error = _redact_syscall_error(
            recorded_error, request, self._secret_parameters(str(request.name))
        )
        await self._access.submit(
            self._context_id,
            Command(
                command_id=command_id,
                name=RECORD_SYSCALL_OUTCOME_UNKNOWN,
                data=RecordSyscallOutcomeUnknown(
                    operation_id=request.operation_id,
                    error=recorded_error,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._clock(),
                ),
            ),
            deadline=self._local_deadline(request.deadline_at),
        )

    async def _record_not_started_terminal(
        self,
        request: SandboxSyscallRequest,
        *,
        command_name: CommandName,
        payload: RecordSyscallTimedOut | RecordSyscallCancelled,
        suffix: str,
    ) -> None:
        sanitized_payload = payload.model_copy(
            update={
                "error": _redact_syscall_error(
                    payload.error, request, self._secret_parameters(str(request.name))
                )
            }
        )
        await self._access.submit(
            self._context_id,
            Command(
                command_id=derive_syscall_command_id(request.operation_id, suffix),
                name=command_name,
                data=sanitized_payload,
            ),
            deadline=self._local_deadline(request.deadline_at),
        )

    def _local_deadline(self, deadline_at: OccurredAt) -> LocalDeadline:
        remaining = max(0.0, float(deadline_at) - float(self._clock()))
        remaining += effect_deadline_extension()
        return LocalDeadline(anyio.current_time() + remaining)

    def _request_to_record(self, request: SyscallRequest) -> SyscallRequest:
        redacted = redact_syscall_request(
            request, self._secret_parameters(str(request.name))
        )
        if request.name == MODEL_INFER_SYSCALL:
            return redacted
        return redacted.model_copy(
            update={
                "arguments": spill_json_value(
                    redacted.arguments,
                    repository=self._value_repository,
                    created_at=self._clock(),
                )
            }
        )

    def _result_to_record(
        self,
        result: SyscallResult,
        request: SyscallRequest | SandboxSyscallRequest,
    ) -> SyscallResult:
        redacted = _redact_syscall_result(
            result, request, self._secret_parameters(str(request.name))
        )
        if request.name == MODEL_INFER_SYSCALL:
            return redacted
        return redacted.model_copy(
            update={
                "value": spill_json_value(
                    redacted.value,
                    repository=self._value_repository,
                    created_at=self._clock(),
                )
            }
        )

    def _sandbox_reply(
        self,
        request: SandboxSyscallRequest,
        outcome: RecordedSyscallOutcome,
    ) -> SandboxSyscallReply:
        if isinstance(outcome, RecordedSyscallSuccess):
            outcome = outcome.model_copy(
                update={
                    "result": outcome.result.model_copy(
                        update={
                            "value": resolve_json_value(
                                outcome.result.value,
                                repository=self._value_repository,
                            )
                        }
                    )
                }
            )
        return _sandbox_result(request, outcome)

    def _result_authority(self, tool_name: str | None) -> MessageAuthority:
        """Capture the standing of what this call returns when it is dispatched.

        A syscall no Tool scope raised is the runtime's own; one a callable
        raised carries that callable's declaration, so every later record of
        the Operation -- its readiness included -- states the same value.
        """

        if tool_name is None:
            return MessageAuthority.RUNTIME
        return self._callable_result_authority(tool_name)


def _record_hook_error(
    request: SandboxSyscallRequest,
    entry: SelectedHook,
    hook_input: HookInput,
    *,
    reason: str,
    exception_type: str | None,
) -> None:
    logger.bind(
        event="plugin.hook_error",
        plugin=entry.plugin,
        hook=entry.hook.name,
        phase=hook_input.phase.value,
        tool_name=hook_input.tool_name,
        context_id=str(hook_input.context_id),
        run_id=str(hook_input.run_id),
        step_id=str(hook_input.step_id),
        operation_id=str(request.operation_id),
        reason=reason,
        exception_type=exception_type,
    ).error(
        "Plugin hook error | event=plugin.hook_error plugin={} hook={} phase={} "
        "reason={} exception_type={}",
        entry.plugin,
        entry.hook.name,
        hook_input.phase.value,
        reason,
        exception_type,
    )


def _tool_outcome_report(
    request: SyscallRequest | SandboxSyscallRequest,
) -> ToolOutcomeReport:
    """Validate the one report a visible Tool call's boundary syscall carries."""

    arguments = request.arguments
    if not isinstance(arguments, dict):
        raise ValueError(
            "recorded_syscall_dispatcher._tool_outcome_report: the tool "
            "outcome boundary carries a JSON object; "
            f"tool_name={request.tool_name!r} "
            f"actual_type={type(arguments).__name__}"
        )
    if TOOL_OUTCOME_ARGUMENT not in arguments:
        raise ValueError(
            "recorded_syscall_dispatcher._tool_outcome_report: the tool "
            f"outcome boundary carries its report under {TOOL_OUTCOME_ARGUMENT!r}; "
            f"tool_name={request.tool_name!r} "
            f"actual_keys={sorted(arguments)!r}"
        )
    return TOOL_OUTCOME_REPORT.validate_python(arguments[TOOL_OUTCOME_ARGUMENT])


def _reported_tool_outcome(request: SyscallRequest) -> RecordedSyscallOutcome:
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
        # An expected failure the sandbox itself raised (a CheckFailed) states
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


def _untrusted_terminal_error(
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


def _refusal_error(refusal: HookRefusal, *, call: str) -> SyscallError:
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


def _hook_arguments(request: SandboxSyscallRequest) -> JsonObject:
    arguments = request.arguments
    if isinstance(arguments, dict):
        return arguments
    raise ValueError(
        "recorded_syscall_dispatcher._hook_arguments: a hooked tool call must "
        "carry JSON object arguments; "
        f"actual_type={type(arguments).__name__} "
        f"tool_name={request.tool_name!r} "
        f"operation_id={request.operation_id!r} "
        f"step_id={request.step_id!r}"
    )


def _sandbox_result(
    request: SandboxSyscallRequest,
    outcome: RecordedSyscallOutcome,
) -> SandboxSyscallReply:
    return SandboxSyscallReply(
        operation_id=request.operation_id,
        outcome=outcome,
    )


def _redaction_replacements(
    request: SyscallRequest | SandboxSyscallRequest,
    secret_parameters: tuple[str, ...] = (),
) -> tuple[tuple[str, str], ...]:
    """The secrets this call's own arguments carried, derived once.

    The tool-outcome boundary is the one syscall whose arguments are not a
    call's arguments but the value a call produced. The sandbox has already
    redacted that report against the real call's arguments
    (``_record_visible_tool_call``), so a second derivation here would have no
    argument to protect and would read the reported value as its own secret:
    a returned field merely *named* like a credential would be replaced in the
    Agent's own record of what it just called.
    """

    if request.name == TOOL_OUTCOME_SYSCALL:
        return ()
    return secret_argument_replacements(request.arguments, secret_parameters)


def _redact_syscall_result(
    result: SyscallResult,
    request: SyscallRequest | SandboxSyscallRequest,
    secret_parameters: tuple[str, ...] = (),
) -> SyscallResult:
    replacements = _redaction_replacements(request, secret_parameters)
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
    replacements = _redaction_replacements(request, secret_parameters)
    if not replacements:
        return request
    return request.model_copy(
        update={
            "arguments": redact_exact_json(request.arguments, replacements),
        }
    )


def _redact_syscall_error(
    error: SyscallError,
    request: SyscallRequest | SandboxSyscallRequest,
    secret_parameters: tuple[str, ...] = (),
) -> SyscallError:
    return redact_syscall_error(
        error, _redaction_replacements(request, secret_parameters)
    )


__all__ = [
    "BoundVfsSyscallExecutor",
    "CallableResultAuthorityResolver",
    "MailboxHandleBindingReceiver",
    "OperationOriginResolver",
    "RecordedSandboxSyscallDispatcher",
    "SandboxSyscallExecutor",
    "StepKernelContextFactory",
    "ToolPostUseHookContractViolation",
    "VisibleToolOwnerResolver",
    "step_operation_origin",
]
