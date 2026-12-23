"""Sandbox built-in objects and tool module proxies.

These are language-level mechanisms injected directly into the agent's namespace
by bootstrap._build_namespace — they are NOT registered tools and do NOT appear
in the tools listing or module metadata declarations.

Lifecycle:
  - `import name`  → patched __import__ → Module object
  - `del module`   → TaskExecutionNamespace.__delitem__ → _cleanup_module_async
"""

from __future__ import annotations

import contextlib
import inspect
import time
import types as _types
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from perdura.abi.execution.agent_failure import (
    FailureClause,
    argument_refusal_sentence,
    binding_issues,
    call_label,
    exception_failure_sentence,
    failure_clause,
    generic_failure_sentence,
    is_developer_text,
    validation_issues,
)
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.expected_failure import expected_failure_sentence
from perdura.abi.execution.sandbox import ISandboxCtx, ToolRuntime
from perdura.abi.execution.syscall import (
    OperationFailed,
    OperationFailure,
    SyscallError,
    redact_syscall_error,
)
from perdura.abi.execution.tool_outcome import (
    ToolOutcomeReport,
    ToolRaised,
    ToolReturned,
)
from perdura.abi.execution.verification import CheckFailed
from perdura.abi.json import JsonValue
from perdura.abi.plugin.security import secret_parameter_names
from perdura.abi.tool.based_on import based_on_scope, source_references
from perdura.abi.tool.catalog import reachable_handle_specs
from perdura.abi.tool.definition import ToolCallOutcome, ToolGistContractError
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.results import (
    mark_failure_reported,
    strip_implementation_traceback,
)
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    HandleSpec,
    ToolEffect,
    ToolGist,
    ToolResultEmission,
    ToolReturnKind,
    ToolSpec,
)
from perdura.abi.tool.submitted_handle import (
    resolve_submitted,
    submitting_or_awaitable,
)
from perdura.infra.runtime.sandbox.syscall_bus import (
    SandboxCtxBus,
    call_label_scope,
)
from perdura.kernel.execution.handle_registry import (
    HANDLE_CLASS_REGISTRY,
    handle_spec_for_type_name,
)
from perdura.kernel.execution.namespace_generation import (
    KernelBindingPath,
    KernelBoundIdentity,
)
from perdura.kernel.execution.public_value_projection import project_agent_json
from perdura.primitive.text_redaction import (
    redact_exact_json,
    redact_exact_object,
    redact_exact_text,
    secret_argument_replacements,
)
from pydantic import ValidationError

if TYPE_CHECKING:
    from perdura.infra.runtime.sandbox.process_state import (
        SandboxProcessContext,
        _ToolInvocation,
    )


@runtime_checkable
class ToolInvocationContext(Protocol):
    def tool_scope(
        self,
        tool_name: str,
        effect: ToolEffect | None,
    ) -> AbstractContextManager[_ToolInvocation]: ...

    def append_tool_call(
        self,
        *,
        invocation: _ToolInvocation,
        args: object,
        result: JsonValue,
        duration_ms: float,
        error: str | None,
    ) -> None: ...

    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None: ...


def _require_tool_invocation_context(ctx: object) -> ToolInvocationContext:
    if not isinstance(ctx, ToolInvocationContext):
        raise TypeError(
            "visible tool invocation requires the runtime-owned bookkeeping seam; "
            f"actual_context={type(ctx).__name__!r}"
        )
    return ctx


@dataclass(frozen=True)
class _RaisedOutcome:
    """How a visible Tool call ended when its body raised."""

    exception_type: str
    message: str
    operation_error: SyscallError | None
    # What the Agent reads, assigned here once: the failing subsystem's own
    # sentence, the one an expected failure states, or the exception's plain
    # text or generic sentence.
    agent_sentence: str
    # The sentence came from an expected failure's typed fields.
    expected: bool

    def redacted(self, replacements: tuple[tuple[str, str], ...]) -> _RaisedOutcome:
        return _RaisedOutcome(
            exception_type=self.exception_type,
            message=redact_exact_text(self.message, replacements),
            operation_error=(
                None
                if self.operation_error is None
                else redact_syscall_error(self.operation_error, replacements)
            ),
            agent_sentence=redact_exact_text(self.agent_sentence, replacements),
            expected=self.expected,
        )

    @property
    def states_the_failure(self) -> bool:
        """Whether the tool result row this outcome mints states the failure itself."""

        return self.expected


def _raised_outcome(error: BaseException) -> _RaisedOutcome:
    """Describe a raised call the way the Agent's own exception describes it.

    An ``OperationFailure`` keeps the failing subsystem's ``SyscallError`` so a
    decision reads typed fields rather than parsing text; carrying it here is
    what lets the mailbox say the same thing the caught exception says.
    """

    if isinstance(error, OperationFailure):
        return _RaisedOutcome(
            exception_type=type(error).__name__,
            message=repr(error),
            operation_error=error.error,
            agent_sentence=error.error.agent_sentence,
            expected=error.error.expected,
        )
    expected = expected_failure_sentence(error)
    return _RaisedOutcome(
        exception_type=type(error).__name__,
        message=repr(error),
        operation_error=None,
        agent_sentence=expected
        if expected is not None
        else exception_failure_sentence(None, error),
        expected=expected is not None,
    )


@dataclass(frozen=True)
class _PublishedOutcome:
    """One call's outcome, projected and redacted once for every plane."""

    gist: JsonValue
    raised: _RaisedOutcome | None


def _named_arguments(
    fn: Callable[..., object],
    call_args: tuple[object, ...],
    call_kwargs: dict[str, object],
) -> dict[str, object]:
    """The call's arguments by parameter name, positional ones bound."""

    named_arguments = dict(call_kwargs)
    positional = iter(call_args)
    for parameter in inspect.signature(fn).parameters.values():
        if parameter.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            try:
                named_arguments[parameter.name] = next(positional)
            except StopIteration:
                break
        elif parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            named_arguments[parameter.name] = list(positional)
    return named_arguments


def _masked_call_label(
    tool_name: str,
    fn: Callable[..., object],
    call_args: tuple[object, ...],
    call_kwargs: dict[str, object],
) -> str:
    """`tool(key=value, ...)` with this call's secret parameters replaced."""

    try:
        named_arguments = _named_arguments(fn, call_args, call_kwargs)
    except (TypeError, ValueError):
        return tool_name
    replacements = secret_argument_replacements(
        named_arguments, secret_parameter_names(fn)
    )
    masked = redact_exact_object(named_arguments, replacements)
    return call_label(tool_name, masked) or tool_name


def _record_visible_tool_call(
    ctx: ToolInvocationContext,
    *,
    invocation: _ToolInvocation,
    fn: Callable[..., object],
    call_args: tuple[object, ...],
    call_kwargs: dict[str, object],
    contract_payload: dict[str, str],
    gist: object,
    receipt: object,
    duration_ms: float,
    raised: _RaisedOutcome | None,
) -> _PublishedOutcome:
    """Record one visible Tool call in the Step's audit, and return its planes.

    Every plane is projected and redacted exactly once here, by one function, so
    a call that returns a plain value reaches the audit and the Host with the
    identical projection rather than two derivations of one object.
    """

    raw_args = {
        "args": list(call_args),
        "kwargs": call_kwargs,
        "contract": contract_payload,
    }
    projected_gist = project_agent_json(gist)
    projected_receipt = project_agent_json(receipt)
    named_arguments = _named_arguments(fn, call_args, call_kwargs)
    replacements = secret_argument_replacements(
        named_arguments, secret_parameter_names(fn)
    )
    redacted_raise = None if raised is None else raised.redacted(replacements)
    ctx.append_tool_call(
        invocation=invocation,
        args=redact_exact_object(raw_args, replacements),
        result=redact_exact_json(projected_receipt, replacements),
        duration_ms=duration_ms,
        error=(None if redacted_raise is None else redacted_raise.message),
    )
    return _PublishedOutcome(
        gist=redact_exact_json(projected_gist, replacements),
        raised=redacted_raise,
    )


async def _report_visible_tool_call(
    ctx: ToolInvocationContext,
    published: _PublishedOutcome,
) -> None:
    """Carry one call's outcome across to the Host as its own single fact.

    This runs after the local record because it is the only step that can fail,
    and losing the crossing must not also lose the Step's own audit.
    """

    raised = published.raised
    if raised is None:
        await ctx.report_tool_outcome(ToolReturned(value=published.gist))
        return
    await ctx.report_tool_outcome(
        ToolRaised(
            exception_type=raised.exception_type,
            developer=DeveloperDiagnostic(summary=raised.message),
            operation_error=raised.operation_error,
            agent_sentence=raised.agent_sentence,
            expected=raised.expected,
        )
    )


def require_synchronous_tool_performs_nothing(tool_name: str, spec: ToolSpec) -> None:
    """Reject a synchronous call that owes the Host a control-plane fact.

    Reporting a call's outcome to the Host is an await, so a callable that is
    not a coroutine function can only be one that performs nothing: a pure
    constructor hands the Agent's namespace a value and touches no host state,
    which is why it has no outcome to report and no Message to lose. Any other
    synchronous tool would be silently unable to comply.
    """

    execution = spec.execution
    if (
        execution is not None
        and execution.kind is CallableExecutionKind.PURE_CONSTRUCTOR
    ):
        return
    raise TypeError(
        "bootstrap_builtins: a synchronous visible tool must declare "
        f"{CallableExecutionKind.PURE_CONSTRUCTOR.value!r} execution, because "
        "reporting a call's outcome to the Host is an await; "
        f"tool_name={tool_name!r} "
        f"declared_execution={None if execution is None else execution.kind.value!r}"
    )


def _split_tool_outcome(
    result: object, *, tool_name: str, contract_payload: dict[str, str]
) -> ToolCallOutcome[object]:
    """Separate what one call returned into the planes its callable declared.

    A callable that declared ``value`` said its return value is its gist, so
    its plain result is all three planes; if it names the planes itself, its
    gist must be that same value. A callable that declared ``digest`` names
    its gist in a ToolCallOutcome, and a plain result from one is a contract
    violation: nothing here makes a value a gist its callable did not
    declare. A callable that declared ``SUPPRESS`` mints no row and has no
    gist; any other callable that states no form is refused.
    """
    declared = contract_payload.get("gist", "")
    if isinstance(result, ToolCallOutcome):
        if declared == ToolGist.VALUE.value and result.gist is not result.return_value:
            raise ToolGistContractError(
                "visible tool declared gist 'value' but authored a gist that is "
                f"not its return value; tool={tool_name!r}; declare gist "
                "'digest' for a callable that writes its own gist"
            )
        return ToolCallOutcome(
            return_value=result.return_value,
            gist=result.gist,
            receipt_payload=result.receipt_payload,
        )
    if declared == ToolGist.DIGEST.value:
        raise ToolGistContractError(
            "visible tool declared gist 'digest' but returned a plain value; "
            f"tool={tool_name!r} actual_type={type(result).__name__!r}; return "
            "perdura.abi.tool.gist.digest_outcome(value, digest)"
        )
    if declared == ToolGist.VALUE.value:
        return ToolCallOutcome(return_value=result, gist=result, receipt_payload=result)
    if contract_payload.get("result_emission") == ToolResultEmission.SUPPRESS.value:
        return ToolCallOutcome(return_value=result, gist=None, receipt_payload=result)
    raise ToolGistContractError(
        "visible tool declares no gist form for the row it emits; "
        f"tool={tool_name!r} declared={declared!r}; declare ToolGist.VALUE or "
        "ToolGist.DIGEST on its spec"
    )


def _validate_handle_return(
    *,
    tool_name: str,
    contract_payload: dict[str, str],
    result: object,
) -> None:
    return_kind = contract_payload.get("return_kind", "")
    handle_type = contract_payload.get("handle_type", "")
    singular_kinds = {
        ToolReturnKind.HANDLE.value,
        ToolReturnKind.ASYNC_HANDLE.value,
    }
    if return_kind in singular_kinds:
        if isinstance(result, BaseHandle) and type(result).__name__ == handle_type:
            return
        raise TypeError(
            "visible tool returned a value that violates its Handle contract; "
            f"tool={tool_name!r} return_kind={return_kind!r} "
            f"expected_handle_type={handle_type!r} "
            f"actual_type={type(result).__name__!r}"
        )
    if return_kind != ToolReturnKind.HANDLE_COLLECTION.value:
        return
    if not isinstance(result, list | tuple):
        raise TypeError(
            "visible tool returned a value that violates its Handle collection "
            f"contract; tool={tool_name!r} expected_handle_type={handle_type!r} "
            f"actual_type={type(result).__name__!r}"
        )
    invalid_types = sorted(
        {
            type(item).__name__
            for item in result
            if not isinstance(item, BaseHandle) or type(item).__name__ != handle_type
        }
    )
    if not invalid_types:
        return
    raise TypeError(
        "visible tool returned a heterogeneous or invalid Handle collection; "
        f"tool={tool_name!r} expected_handle_type={handle_type!r} "
        f"invalid_types={invalid_types!r}"
    )


class ToolArgumentBindingError(TypeError):
    """A visible Tool call's arguments did not bind to its real Python signature.

    ``TypeError`` is caught broadly across this codebase, including by the
    Agent's own ``except TypeError``/``except Exception`` in its code, so this
    stays a ``TypeError`` subclass rather than an unrelated exception type.
    What changes is that the callable's real signature travels as its own
    field (``signature``) instead of being string-concatenated into the
    message: a consumer reads ``.tool_name``/``.signature`` directly, and
    never has to parse a "Correct signature: ..." sentence back out of
    ``str(exc)`` (MBX-014's two-layer error crossing: this is the field a
    later Agent-facing sentence is built from, not the sentence itself).
    """

    def __init__(
        self,
        *,
        tool_name: str,
        signature: str,
        description: str,
        binding_message: str,
    ) -> None:
        self.tool_name = tool_name
        self.signature = signature
        self.description = description
        self.binding_message = binding_message
        super().__init__(binding_message)

    def __str__(self) -> str:
        return self.binding_message

    @property
    def agent_sentence(self) -> str:
        """The refusal in the tool's own terms, which names the tool itself."""
        return self.binding_message


def _public_call_args(call_args: tuple[object, ...]) -> tuple[object, ...]:
    """The arguments the Agent wrote: a top-level tool receives its bus first."""

    if call_args and isinstance(call_args[0], SandboxCtxBus):
        return call_args[1:]
    return call_args


def _agent_facing_exception(
    exc: Exception,
    *,
    tool_name: str,
    doc_name: str,
    signature: str,
    description: str,
    call_args: tuple[object, ...],
    call_kwargs: dict[str, object],
) -> Exception:
    """The exception one visible call ends with, stated in the tool's terms.

    A failure that already states its sentence -- a Host-recorded
    ``OperationFailure``, an expected failure, a nested refusal -- is left as
    it is. A refused argument, whether the call did not bind to the public
    signature or a pydantic model refused a value, is restated by the shared
    argument renderer. Any other exception whose text is developer text gets
    the generic sentence; the tool's own Agent-facing text is kept.
    """

    if (
        isinstance(exc, OperationFailure | ToolArgumentBindingError)
        or expected_failure_sentence(exc) is not None
    ):
        return exc
    if isinstance(exc, ValidationError):
        return ToolArgumentBindingError(
            tool_name=tool_name,
            signature=signature,
            description=description,
            binding_message=argument_refusal_sentence(
                doc_name, validation_issues(exc, signature)
            ),
        )
    text = str(exc)
    if isinstance(exc, TypeError):
        issues = binding_issues(signature, _public_call_args(call_args), call_kwargs)
        if type(exc) is not TypeError and text.strip() and not is_developer_text(text):
            message = text
        elif issues is not None:
            message = argument_refusal_sentence(doc_name, issues)
        elif text.strip() and not is_developer_text(text):
            message = text
        else:
            message = generic_failure_sentence(doc_name, FailureClause.ARGUMENTS)
        return ToolArgumentBindingError(
            tool_name=tool_name,
            signature=signature,
            description=description,
            binding_message=message,
        )
    if text.strip() and not is_developer_text(text):
        return exc
    # The exception keeps its type, so the Agent's own `except` still catches
    # it; the planes the Agent reads take this sentence. An exception type
    # without an instance dictionary keeps its text.
    with contextlib.suppress(AttributeError, TypeError):
        exc.__dict__["agent_sentence"] = generic_failure_sentence(
            doc_name, failure_clause(exc)
        )
    return exc


def _public_exception(error: Exception) -> Exception:
    """Retain recorded diagnostics while the caller catches a public type."""

    if isinstance(error, CheckFailed) or type(error).__module__ == "builtins":
        return error
    sentence = expected_failure_sentence(error) or str(error)
    if isinstance(error, OperationFailed):
        # A fresh instance of the same type: a subclass such as
        # ShellBoundaryDenied rebuilds its documented fields from the error it
        # is constructed from, as its own unpickling does.
        return type(error)(error.error)
    if isinstance(error, OperationFailure):
        return error
    if isinstance(error, TypeError):
        return TypeError(sentence)
    if isinstance(error, PermissionError):
        # A refused authority stays a refusal the code can catch as one.
        return PermissionError(sentence)
    if isinstance(error, ValueError):
        return ValueError(sentence.removeprefix("ValueError: "))
    return ValueError(sentence)


async def invoke_visible_tool_async(
    ctx: ISandboxCtx | SandboxProcessContext,
    *,
    tool_name: str,
    signature: str,
    description: str,
    contract_payload: dict[str, str],
    fn: Callable[..., object],
    call_args: tuple[object, ...],
    call_kwargs: dict[str, object],
    doc_name: str | None = None,
) -> object:
    invocation_ctx = _require_tool_invocation_context(ctx)
    started_at = time.monotonic()
    raised: _RaisedOutcome | None = None
    raised_exception: Exception | None = None
    gist: object = None
    receipt_payload: object = None
    signal_exit = False
    with (
        invocation_ctx.tool_scope(
            tool_name, _declared_effect(contract_payload)
        ) as invocation,
        call_label_scope(_masked_call_label(tool_name, fn, call_args, call_kwargs)),
    ):
        try:
            call_args = tuple([await resolve_submitted(arg) for arg in call_args])
            call_kwargs = {
                key: await resolve_submitted(value)
                for key, value in call_kwargs.items()
            }
            references: tuple[str, ...] = ()
            if invocation is not None and invocation.effect is ToolEffect.MUTATE:
                references = source_references(call_kwargs.pop("based_on", None))
            with based_on_scope(references):
                result = fn(*call_args, **call_kwargs)
                if inspect.isawaitable(result):
                    raw_result = await result
                else:
                    raw_result = result
            outcome = _split_tool_outcome(
                raw_result, tool_name=tool_name, contract_payload=contract_payload
            )
            _validate_handle_return(
                tool_name=tool_name,
                contract_payload=contract_payload,
                result=outcome.return_value,
            )
            gist = outcome.gist
            receipt_payload = outcome.receipt_payload
            return outcome.return_value
        except Exception as exc:
            stated = _agent_facing_exception(
                exc,
                tool_name=tool_name,
                doc_name=doc_name or tool_name,
                signature=signature,
                description=description,
                call_args=call_args,
                call_kwargs=call_kwargs,
            )
            raised = _raised_outcome(stated)
            public = _public_exception(stated)
            if public is not exc:
                raised_exception = public
                raise public from stated
            raised_exception = exc
            strip_implementation_traceback(exc)
            raise
        except BaseException:
            # Control-flow signals (e.g. SuspendSignal) unwind the step: they are
            # not a call outcome, so neither plane records one.
            signal_exit = True
            raise
        finally:
            if not signal_exit:
                await _report_visible_tool_call(
                    invocation_ctx,
                    _record_visible_tool_call(
                        invocation_ctx,
                        invocation=invocation,
                        fn=fn,
                        call_args=call_args,
                        call_kwargs=call_kwargs,
                        contract_payload=contract_payload,
                        gist=gist,
                        receipt=receipt_payload,
                        duration_ms=(time.monotonic() - started_at) * 1000,
                        raised=raised,
                    ),
                )
                # The row that states an expected failure is minted now, so this
                # exact exception object may be left to it: the Step's report
                # reads the mark instead of repeating the sentence.
                if (
                    raised is not None
                    and raised.states_the_failure
                    and raised_exception is not None
                ):
                    mark_failure_reported(raised_exception)


def invoke_visible_tool_sync(
    ctx: ISandboxCtx | SandboxProcessContext,
    *,
    tool_name: str,
    signature: str,
    description: str,
    contract_payload: dict[str, str],
    fn: Callable[..., object],
    call_args: tuple[object, ...],
    call_kwargs: dict[str, object],
    doc_name: str | None = None,
) -> object:
    """Invoke one pure constructor, which performs nothing and reports nothing.

    A pure constructor hands the Agent's namespace a value without touching
    host state, so there is no outcome for the Host to learn and no crossing to
    await. It is still a visible call, so the Step's audit still records it.
    """

    invocation_ctx = _require_tool_invocation_context(ctx)
    started_at = time.monotonic()
    raised: _RaisedOutcome | None = None
    gist: object = None
    receipt_payload: object = None
    signal_exit = False
    with invocation_ctx.tool_scope(
        tool_name, _declared_effect(contract_payload)
    ) as invocation:
        try:
            outcome = _split_tool_outcome(
                fn(*call_args, **call_kwargs),
                tool_name=tool_name,
                contract_payload=contract_payload,
            )
            _validate_handle_return(
                tool_name=tool_name,
                contract_payload=contract_payload,
                result=outcome.return_value,
            )
            gist = outcome.gist
            receipt_payload = outcome.receipt_payload
            return outcome.return_value
        except Exception as exc:
            stated = _agent_facing_exception(
                exc,
                tool_name=tool_name,
                doc_name=doc_name or tool_name,
                signature=signature,
                description=description,
                call_args=call_args,
                call_kwargs=call_kwargs,
            )
            raised = _raised_outcome(stated)
            public = _public_exception(stated)
            if public is not exc:
                raise public from stated
            strip_implementation_traceback(exc)
            raise
        except BaseException:
            signal_exit = True
            raise
        finally:
            if not signal_exit:
                _record_visible_tool_call(
                    invocation_ctx,
                    invocation=invocation,
                    fn=fn,
                    call_args=call_args,
                    call_kwargs=call_kwargs,
                    contract_payload=contract_payload,
                    gist=gist,
                    receipt=receipt_payload,
                    duration_ms=(time.monotonic() - started_at) * 1000,
                    raised=raised,
                )


def _declared_effect(contract_payload: dict[str, str]) -> ToolEffect | None:
    """The effect a visible call's contract declares, if it states one."""

    declared = contract_payload.get("effect")
    return None if declared is None else ToolEffect(declared)


def tool_contract_payload(spec: ToolSpec) -> dict[str, str]:
    return {
        "effect": spec.effect.value,
        "return_kind": spec.return_kind.value,
        "result_emission": spec.result_emission.value,
        "gist": "" if spec.gist is None else spec.gist.value,
        "handle_type": spec.handle_type,
    }


class _ToolInvoker:
    def __init__(self, fn: Callable[..., object]) -> None:
        self._fn = fn

    def __call__(self, *args: object, **kwargs: object) -> object:
        return self._fn(*args, **kwargs)


class AssertionMarker(KernelBoundIdentity):
    """Persist the marker as a kernel symbol, never as live process resources."""

    kernel_binding_path: KernelBindingPath = ("__perdura_assert__",)

    def __init__(self, ctx: SandboxProcessContext) -> None:
        self._ctx = ctx

    def __call__(self) -> None:
        self._ctx.step_assert_executed = True


class BoundToolMethod(KernelBoundIdentity):
    """Typed async callable wrapping a Module tool with introspectable metadata.

    Stores metadata as instance attributes so static type checkers can resolve
    them without treating a function object as having arbitrary attributes.
    """

    def __init__(
        self,
        fn: Callable[..., Awaitable[object]],
        name: str,
        qualname: str,
        doc: str,
        tool_signature: str,
        kernel_binding_path: KernelBindingPath,
        ctx: ISandboxCtx | None = None,
        check_failed: type[BaseException] | None = None,
    ) -> None:
        self._fn = fn
        self.__name__ = name
        self.__qualname__ = qualname
        self.__doc__: str | None = doc
        self._tool_signature = tool_signature
        self._tool_full_doc = doc
        self._ctx = ctx
        self.kernel_binding_path = kernel_binding_path
        if check_failed is not None:
            self.CheckFailed = check_failed

    def __call__(self, *args: object, **kwargs: object) -> Awaitable[object]:
        return self._fn(*args, **kwargs)


class BoundSyncToolMethod(KernelBoundIdentity):
    """Synchronous counterpart of ``BoundToolMethod``.

    A pure constructor stays callable without ``await``; the object form
    (rather than a closure) is what lets the binding carry its kernel symbol
    across a generation.
    """

    def __init__(
        self,
        fn: Callable[..., object],
        name: str,
        qualname: str,
        doc: str,
        tool_signature: str,
        kernel_binding_path: KernelBindingPath,
        check_failed: type[BaseException] | None = None,
    ) -> None:
        self._fn = fn
        self.__name__ = name
        self.__qualname__ = qualname
        self.__doc__: str | None = doc
        self._tool_signature = tool_signature
        self._tool_full_doc = doc
        self.kernel_binding_path = kernel_binding_path
        if check_failed is not None:
            self.CheckFailed = check_failed

    def __call__(self, *args: object, **kwargs: object) -> object:
        return self._fn(*args, **kwargs)


def _declared_handle_spec(handle_type: str) -> HandleSpec | None:
    if not HANDLE_CLASS_REGISTRY.is_declared(handle_type):
        return None
    return handle_spec_for_type_name(handle_type)


class Module(_types.ModuleType):
    """Proxy to a built-in tool module injected into the sandbox namespace.

    Attribute access creates async callables bound to registered tool instances.
    Every attribute lookup must resolve to a tool registered in _tool_instances;
    unknown attributes raise AttributeError immediately.

    Supports dir(), help(), del, and the man() built-in for introspection.
    """

    # Marker for TaskExecutionNamespace.__delitem__ duck-typing (avoids circular import).
    _is_module: bool = True

    def __init__(
        self,
        ctx: SandboxProcessContext,
        name: str,
        tool_names: list[str],
        description: str = "",
        tool_descriptions: dict[str, str] | None = None,
        tool_signatures: dict[str, str] | None = None,
        short_name: str = "",
        tool_instances: dict[str, ToolRuntime] | None = None,
        module_handle: object | None = None,
    ) -> None:
        super().__init__(name, description or f"Module: {name}")
        self._ctx = ctx
        self._name = name
        self._short_name = short_name or name.rsplit(".", 1)[-1]
        self._root_path: str = ""
        self._tool_names = list(tool_names)
        self._tool_descriptions = tool_descriptions or {}
        self._tool_signatures = tool_signatures or {}
        self._tool_instances: dict[str, ToolRuntime] = tool_instances or {}
        self._module_handle = module_handle
        self.__doc__ = description or f"Module: {name}"

    @property
    def name(self) -> str:
        """The module's registry name."""
        return self._name

    def tool_signature(self, tool_name: str) -> str | None:
        """The signature this module registered for `tool_name`, if any."""

        return self._tool_signatures.get(tool_name)

    def __dir__(self) -> list[str]:
        state_attrs = []
        if self._module_handle is not None:
            state_attrs = [
                attr for attr in dir(self._module_handle) if not attr.startswith("_")
            ]
        # "Available tools" (below, and in the AttributeError this drives)
        # must list only real tools, submodules and public state -- never a
        # dunder such as "__doc__", which is a module-object attribute, not a
        # registered callable, and would otherwise look like one to a caller
        # reading this listing after a misspelled tool name.
        return sorted({*self._tool_names, *state_attrs, "name"})

    def __getattr__(
        self, name: str
    ) -> object:  # Type-boundary rationale: ModuleType.__getattr__ returns Any; this module can expose async callables, sync handles, and nested modules.
        tool_name = name
        if tool_name.startswith("_"):
            raise AttributeError(tool_name)

        full_doc, sig_str = self._resolve_tool_docs(tool_name)

        # Prefer direct tool instance binding — preserves correct Python return
        # types and correct sys_* call paths.
        if tool_name in self._tool_instances:
            tool = self._tool_instances[tool_name]
            if not callable(tool):
                raise TypeError(f"Tool {tool_name!r} is not callable")
            tool_call = tool.__call__
            spec = tool.spec.model_copy(update={"module": self._short_name})
            tool_invoker = _ToolInvoker(tool_call)

            # A tool whose ``__call__`` is not a coroutine function stays
            # callable without ``await``; `invoke_visible_tool_sync` refuses
            # any such tool that is not a pure constructor.
            binding_path = self._kernel_binding_path(tool_name)
            if not inspect.iscoroutinefunction(tool_call):
                require_synchronous_tool_performs_nothing(tool_name, spec)
                return BoundSyncToolMethod(
                    self._make_sync_bound_tool(
                        tool_name=tool_name,
                        full_doc=full_doc,
                        sig_str=sig_str,
                        spec=spec,
                        tool_invoker=tool_invoker,
                    ),
                    name=tool_name,
                    qualname=f"{self._name}.{tool_name}",
                    doc=full_doc,
                    tool_signature=sig_str,
                    kernel_binding_path=binding_path,
                )

            _bound = self._make_async_bound_tool(
                tool_name=tool_name,
                full_doc=full_doc,
                sig_str=sig_str,
                spec=spec,
                tool_invoker=tool_invoker,
            )
            return BoundToolMethod(
                _bound,
                name=tool_name,
                qualname=f"{self._name}.{tool_name}",
                doc=full_doc,
                tool_signature=sig_str,
                kernel_binding_path=binding_path,
                ctx=SandboxCtxBus(self._ctx),
            )

        submodule = self._nested_module(tool_name)
        if submodule is not None:
            return submodule

        if self._module_handle is not None and hasattr(self._module_handle, tool_name):
            return getattr(self._module_handle, tool_name)

        receivers = "".join(
            f" {sentence}" for sentence in self._receiver_sentences(tool_name)
        )
        raise AttributeError(
            f"Module '{self._short_name}' has no tool '{tool_name}'.{receivers} "
            f"Available tools: {sorted(self._tool_names)}"
        )

    def _receiver_sentences(self, method_name: str) -> tuple[str, ...]:
        """Name each reachable Handle type that declares ``method_name``.

        The walk is the catalog's own (``reachable_handle_specs``) over the
        declared Handle-class registry, rooted at the Handle types this
        module's tools return, so the refusal and [Capabilities] agree on
        which Handle a method belongs to.
        """

        roots = [
            tool.spec.handle_type
            for tool in self._tool_instances.values()
            if tool.spec.handle_type
        ]
        reachable = reachable_handle_specs(roots, _declared_handle_spec)
        return tuple(
            f"{method_name} is a method of {spec.handle_type}; call it on a "
            f"{spec.handle_type} you hold, such as the one "
            f"{self._handle_source(spec.handle_type, reachable)} provides."
            for spec in reachable
            if any(method.name == method_name for method in spec.methods)
        )

    def _handle_source(self, handle_type: str, reachable: list[HandleSpec]) -> str:
        """The declared producer: a module tool, a parent method or a pure property."""

        for key, tool in sorted(self._tool_instances.items()):
            if tool.spec.handle_type == handle_type:
                return f"await {self._short_name}.{key}(...)"
        for parent in reachable:
            for attribute in parent.attributes:
                if attribute.return_handle_type == handle_type:
                    return f"{parent.handle_type}.{attribute.name}"
            for method in parent.methods:
                if method.return_handle_type == handle_type:
                    return f"{parent.handle_type}.{method.name}()"
        # Every reachable type was reached through one of these declared edges.
        raise ValueError(
            f"Module._handle_source: {handle_type!r} is not returned by a tool of "
            f"{self._short_name!r} or by a reachable Handle method or property"
        )

    def _kernel_binding_path(self, tool_name: str) -> KernelBindingPath:
        """Path resolving this tool from the kernel layer of any live process.

        A nested module contributes its own dotted segments, so both
        ``web.request`` and ``work.create`` resolve by walking one segment
        at a time from the top-level kernel name.
        """

        return tuple(f"{self._short_name}.{tool_name}".split("."))

    def _resolve_tool_docs(self, tool_name: str) -> tuple[str, str]:
        full_doc = self._tool_descriptions.get(
            tool_name, f"Call {self._name}.{tool_name}()"
        )
        sig_str = self._tool_signatures.get(
            tool_name, f"await {self._short_name}.{tool_name}(**kwargs) -> object"
        )
        return full_doc, sig_str

    def _nested_module(self, name: str) -> Module | None:
        prefix = f"{name}."
        nested_tools = {
            tool_name.removeprefix(prefix): tool
            for tool_name, tool in self._tool_instances.items()
            if tool_name.startswith(prefix)
        }
        if not nested_tools:
            return None
        descriptions = {
            tool_name.removeprefix(prefix): description
            for tool_name, description in self._tool_descriptions.items()
            if tool_name.startswith(prefix)
        }
        signatures = {
            tool_name.removeprefix(prefix): signature
            for tool_name, signature in self._tool_signatures.items()
            if tool_name.startswith(prefix)
        }
        return Module(
            ctx=self._ctx,
            name=f"{self._name}.{name}",
            tool_names=sorted(nested_tools),
            description=f"Module: {self._name}.{name}",
            tool_descriptions=descriptions,
            tool_signatures=signatures,
            short_name=f"{self._short_name}.{name}",
            tool_instances=nested_tools,
        )

    def _make_sync_bound_tool(
        self,
        *,
        tool_name: str,
        full_doc: str,
        sig_str: str,
        spec: ToolSpec,
        tool_invoker: _ToolInvoker,
    ) -> Callable[..., object]:
        visible_tool_name = f"{self._short_name}.{tool_name}"
        contract_payload = tool_contract_payload(spec)

        def _sync_bound(*args: object, **kwargs: object) -> object:
            return invoke_visible_tool_sync(
                self._ctx,
                tool_name=visible_tool_name,
                signature=sig_str,
                description=full_doc,
                contract_payload=contract_payload,
                fn=tool_invoker,
                call_args=args,
                call_kwargs=kwargs,
            )

        _sync_bound.__name__ = tool_name
        _sync_bound.__qualname__ = f"{self._name}.{tool_name}"
        _sync_bound.__doc__ = full_doc
        return _sync_bound

    def _make_async_bound_tool(
        self,
        *,
        tool_name: str,
        full_doc: str,
        sig_str: str,
        spec: ToolSpec,
        tool_invoker: _ToolInvoker,
    ) -> Callable[..., Awaitable[object]]:
        visible_tool_name = f"{self._short_name}.{tool_name}"
        contract_payload = tool_contract_payload(spec)

        def _bound(*args: object, **kwargs: object) -> Awaitable[object]:
            return submitting_or_awaitable(
                lambda: invoke_visible_tool_async(
                    self._ctx,
                    tool_name=visible_tool_name,
                    signature=sig_str,
                    description=full_doc,
                    contract_payload=contract_payload,
                    fn=tool_invoker,
                    call_args=args,
                    call_kwargs=kwargs,
                ),
                return_kind=contract_payload["return_kind"],
                handle_type=contract_payload["handle_type"],
            )

        _bound.__name__ = tool_name
        _bound.__qualname__ = f"{self._name}.{tool_name}"
        _bound.__doc__ = full_doc
        return _bound

    def __repr__(self) -> str:
        tools = ", ".join(self._tool_names) if self._tool_names else "no tools"
        return f"<Module {self._name!r}: {tools}>"
