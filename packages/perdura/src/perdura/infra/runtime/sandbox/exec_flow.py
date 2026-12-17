"""Sandbox step execution flow."""

from __future__ import annotations

import ast
import asyncio
import builtins
import errno
import inspect
import linecache
import re
import textwrap
import traceback
import types
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import (
    Any,  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    Protocol,
    TypeGuard,
    runtime_checkable,
)

from loguru import logger
from perdura.abi.execution.canonical_code import (
    ParseWarning,
    ReturnNotTaken,
    ReturnNotTakenReason,
    parse_agent_code,
    step_return_refusals,
)
from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.expected_failure import expected_failure_sentence
from perdura.abi.execution.python_value import HandleIdentityField, HandleResultRef
from perdura.abi.execution.run_failure import RunFailed
from perdura.abi.execution.sandbox import StepDeadlineExceeded, SuspendSignal
from perdura.abi.execution.sandbox_submission import SandboxSubmissionKind
from perdura.abi.execution.syscall import OperationFailure
from perdura.abi.execution.value_preview import (
    python_value_text,
)
from perdura.abi.json import validate_json_value
from perdura.abi.tool.async_result import PendingHandleReference
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.results import failure_was_reported
from perdura.abi.tool.unawaited_call import recording_unawaited_calls
from perdura.infra.runtime.sandbox.bootstrap_builtins import ToolArgumentBindingError
from perdura.infra.runtime.sandbox.code_task_scope import managed_code_tasks
from perdura.infra.runtime.sandbox.deadline_stop import (
    AGENT_CODE_FILENAME,
    armed_deadline_stop,
    raise_pending_deadline_stop,
)
from perdura.infra.runtime.sandbox.entropy_bridge import refill_entropy_pool
from perdura.infra.runtime.sandbox.exec_cleanup import (
    flush_pending_vfs_writes_or_emit_failure as _flush_pending_vfs_writes_or_emit_failure,
)
from perdura.infra.runtime.sandbox.exec_output import (
    PrintWriter,
    StepTextAccumulator,
)
from perdura.infra.runtime.sandbox.exec_output import (
    shm_put_python_value_impl as _shm_put_python_value_impl,
)
from perdura.infra.runtime.sandbox.exec_output import (
    validate_inline as _validate_inline,
)
from perdura.infra.runtime.sandbox.native_code_events import native_code_events
from perdura.infra.runtime.sandbox.process_state import (
    SandboxProcessContext,
    resource_usage_snapshot,
    step_resource_usage,
)
from perdura.infra.runtime.sandbox.step_verdict import (
    AgentReturnValue,
    RecordedStepVerdict,
    StepVerdictKind,
)
from perdura.infra.runtime.sandbox.syscall_bus import (
    sys_call as _sys_call,
)
from perdura.infra.runtime.sandbox.syscall_bus import (
    write_msg as _write_msg,
)
from perdura.infra.runtime.sandbox.syscall_refusal import (
    explain_syscall_refusal,
    operation_at_raise_site,
    operation_named_in,
)
from perdura.infra.runtime.sandbox.unawaited_calls import (
    UNAWAITED_CALL_SUMMARY,
    unawaited_calls_sentence,
)
from perdura.kernel.context.code_run_state import (
    WORKSPACE_HANDOFF_SYSCALL,
    CodeDecisionRequest,
    NeedsDecision,
)
from perdura.kernel.execution.namespace_generation import (
    KernelBindingPath,
    KernelBoundIdentity,
)
from perdura.kernel.execution.observation_render import (
    VALUE_EXCERPT_CHARS,
    build_value_excerpt,
)
from perdura.kernel.execution.public_value_projection import (
    PythonValueProjectionMode,
    PythonValuePublicProjection,
    project_python_value,
)
from perdura.kernel.execution.return_not_taken import (
    return_not_taken_sentence,
    return_not_taken_summary,
    return_shape_refusal,
    value_row_text,
)
from perdura.kernel.execution.variable_memory import VariableMemoryReport
from perdura.primitive.identities import StepId, StepSeq
from perdura.primitive.operation_identity import FIRST_SANDBOX_OPERATION_ORDINAL


@runtime_checkable
class _SandboxNS(Protocol):
    """Structural interface for sandbox namespaces (TaskExecutionNamespace).

    Defined here rather than importing TaskExecutionNamespace directly to avoid the
    circular import: bootstrap.py → exec_flow.py.
    TaskExecutionNamespace satisfies this protocol structurally.
    """

    _current_step: int
    _kernel_ns: dict[str, object]
    _var_step: dict[str, int]
    _memory_dirty: set[str]
    _module_changes: list[dict[str, Any]]

    def update_kernel(self, key: str, value: object) -> None: ...
    def delete_kernel(self, key: str) -> None: ...
    def drain_module_changes(self) -> list[dict[str, Any]]: ...
    def flush_memory_accounting(
        self,
        *,
        hard_limit_bytes: int,
        top_n: int,
        max_depth: int,
        max_nodes: int,
        full_recompute_interval_steps: int,
    ) -> VariableMemoryReport: ...


@dataclass
class ToolMaps:
    """Tool bindings and function identities shared by sandbox execution and command dispatch."""

    registered_names: set[str] = field(
        default_factory=set
    )  # names of all registered tools
    signatures: dict[str, str] = field(default_factory=dict)  # name → signature string
    _registered_fns: set[str] = field(default_factory=set)  # user-defined fn names only
    _fn_ids: dict[str, int] = field(
        default_factory=dict
    )  # name → id(fn) for redefinition detection


@dataclass(frozen=True)
class _StepRuntimeContext:
    seq: int
    dedented_code: str
    line_offset: int
    max_var_value_len: int
    stdout_buf: PrintWriter
    stderr_buf: PrintWriter
    submission_kind: SandboxSubmissionKind


def _contract_excerpt(ns: Mapping[str, object]) -> str | None:
    """The declared return contract's excerpt, or None when none is bound."""

    if ns.get("_return_contract") is None:
        return None
    excerpt = ns.get("_return_contract_excerpt")
    return excerpt if isinstance(excerpt, str) else None


def _format_annotation(annotation: object) -> str:
    if annotation is inspect.Signature.empty:
        return "unannotated"
    if isinstance(annotation, str):
        return annotation
    return inspect.formatannotation(annotation)


def _format_default_value(value: object) -> str:
    rendered = repr(value)
    if " object at 0x" in rendered:
        return f"<{type(value).__name__}>"
    return rendered


def _format_parameter(parameter: inspect.Parameter) -> str:
    prefix = ""
    if parameter.kind is inspect.Parameter.VAR_POSITIONAL:
        prefix = "*"
    if parameter.kind is inspect.Parameter.VAR_KEYWORD:
        prefix = "**"

    rendered = f"{prefix}{parameter.name}: {_format_annotation(parameter.annotation)}"
    if parameter.default is not inspect.Parameter.empty:
        rendered = f"{rendered} = {_format_default_value(parameter.default)}"
    return rendered


def _format_function_signature(name: str, fn: object) -> str:
    prefix = "async def" if inspect.iscoroutinefunction(fn) else "def"
    if not callable(fn):
        return f"{prefix} {name}(**kwargs: unannotated) -> unannotated"
    try:
        signature = inspect.signature(fn)
    except (ValueError, TypeError):
        return f"{prefix} {name}(**kwargs: unannotated) -> unannotated"

    positional_parts: list[str] = []
    keyword_only_parts: list[str] = []
    has_var_positional = False
    for parameter in signature.parameters.values():
        if parameter.kind is inspect.Parameter.KEYWORD_ONLY:
            keyword_only_parts.append(_format_parameter(parameter))
            continue
        if parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            has_var_positional = True
        positional_parts.append(_format_parameter(parameter))

    parts = list(positional_parts)
    if keyword_only_parts:
        if not has_var_positional:
            parts.append("*")
        parts.extend(keyword_only_parts)
    return_annotation = _format_annotation(signature.return_annotation)
    return f"{prefix} {name}({', '.join(parts)}) -> {return_annotation}"


def _function_doc_summary(fn: object) -> str:
    doc = inspect.getdoc(fn) or ""
    return doc.strip().split("\n", 1)[0].strip()


def _is_user_defined_function(value: object) -> bool:
    if not isinstance(value, types.FunctionType):
        return False
    return getattr(value, "__module__", None) in {None, "__main__"}


def _sync_fn_registrations(
    ns: dict[
        str, Any
    ],  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    ctx: SandboxProcessContext,
    tool_maps: ToolMaps,
) -> list[
    dict[str, Any]
]:  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    """Diff user-defined functions in ns against the previous step; return fn_changes.

    For each newly defined plain function: register its signature metadata for the
    "Functions:" display only.

    Local invariant — registration must not rebind ns[name]. Agent code calls its
    own functions directly and without await (``result = f(x)``), so ns[name] must
    stay the original callable. The signature string is derived from the callable
    by _format_function_signature; the kernel never dispatches user-defined
    functions through ns, module tools go through the ZMQ syscall mechanism.

    For each previously registered function that is no longer in ns: unregister it.
    Returns a list of change dicts:
      {"name": ..., "sig": ..., "type": ...} — function added/redefined
      {"name": ..., "removed": True}         — function removed
    """
    # Names that were registered as user fns and still exist in ns.
    still_present = {
        name
        for name in tool_maps._registered_fns & set(ns.keys())
        if _is_user_defined_function(ns[name])
    }
    # New plain FunctionType values not yet in the tool registry at all.
    new_fn_names = {
        name
        for name, val in ns.items()
        if _is_user_defined_function(val)
        and not name.startswith("_")
        and name not in tool_maps.registered_names
    }
    # Redefined functions: already registered, still in ns, but identity changed.
    redefined_fn_names = {
        name
        for name in tool_maps._registered_fns
        if name in ns
        and _is_user_defined_function(ns[name])
        and id(ns[name]) != tool_maps._fn_ids.get(name)
    }

    removed = tool_maps._registered_fns - still_present
    changes: list[
        dict[str, Any]
    ] = []  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    current_source_code = getattr(ctx, "_current_source_code", None)
    for name in removed:
        tool_maps.registered_names.discard(name)
        tool_maps.signatures.pop(name, None)
        tool_maps._registered_fns.discard(name)
        tool_maps._fn_ids.pop(name, None)
        changes.append({"name": name, "removed": True})
    for name in new_fn_names | redefined_fn_names:
        fn = ns[name]
        # Keep the original callable in ns; the wrapper belongs only to dispatch.
        # See docstring above for the full rationale.
        sig = _format_function_signature(name, fn)
        doc = _function_doc_summary(fn)
        extracted_source = _extract_top_level_function_source(current_source_code, name)
        if extracted_source is not None:
            fn.__perdura_source__ = extracted_source
        tool_maps.registered_names.add(name)
        tool_maps._registered_fns.add(name)
        tool_maps._fn_ids[name] = id(fn)
        tool_maps.signatures[name] = sig
        fn_type = "async function" if inspect.iscoroutinefunction(fn) else "function"
        change: dict[str, Any] = {"name": name, "sig": sig, "type": fn_type}
        if doc:
            change["doc"] = doc
        changes.append(change)
    return changes


def _extract_top_level_function_source(
    source_code: object,
    function_name: str,
) -> str | None:
    if not isinstance(source_code, str) or not source_code.strip():
        return None
    try:
        module = ast.parse(source_code)
    except SyntaxError:
        return None
    for node in module.body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if node.name != function_name:
            continue
        segment = ast.get_source_segment(source_code, node)
        if isinstance(segment, str):
            normalized = segment.strip()
            if normalized:
                return normalized
    return None


def _flush_variable_memory_guard(
    ns: dict[str, Any],
    ctx: SandboxProcessContext,
) -> VariableMemoryReport | None:
    if not isinstance(ns, _SandboxNS):
        return None
    return ns.flush_memory_accounting(
        hard_limit_bytes=int(ctx.patch["variable_memory_hard_limit_bytes"]),
        top_n=int(ctx.patch["variable_memory_top_n"]),
        max_depth=int(ctx.patch["variable_memory_estimate_max_depth"]),
        max_nodes=int(ctx.patch["variable_memory_estimate_max_nodes"]),
        full_recompute_interval_steps=int(
            ctx.patch["variable_memory_full_recompute_interval_steps"]
        ),
    )


def _memory_limit_reason(report: VariableMemoryReport) -> str:
    return (
        "VariableMemoryLimitExceeded at sandbox variable memory guard:\n"
        f"{report.message}"
    )


# ── FinishSignal ─────────────────────────────────────────────────────────────────


class _FinishSignal(BaseException):
    def __init__(self, payload: AgentReturnValue) -> None:
        self.payload = payload


class _ReturnNotTakenSignal(BaseException):
    """A `return` that may not finish the Task, raised where it stands.

    It derives from `BaseException` so `except Exception` cannot swallow it, and
    the verdict is recorded before it is raised, so `except BaseException`
    cannot erase it: the Step fails at that line either way.
    """

    def __init__(
        self, payload: AgentReturnValue, line: int, not_taken: ReturnNotTaken
    ) -> None:
        self.payload = payload
        self.line = line
        self.not_taken = not_taken


# ── AST helpers ─────────────────────────────────────────────────────────────────


def _extract_agent_frame_info(tb: types.TracebackType, source: str) -> tuple[int, str]:
    """Walk traceback to find the <agent> frame; return (lineno, line_text).

    Falls back to (0, "") if no <agent> frame found.
    Registers source in linecache so linecache.getline works.
    """
    # Register source in linecache under filename "<agent>"
    lines = source.splitlines(keepends=True)
    linecache.cache["<agent>"] = (len(source), None, lines, "<agent>")

    # Walk to innermost <agent> frame
    agent_lineno = 0
    current: types.TracebackType | None = tb
    while current is not None:
        frame = current.tb_frame
        if frame.f_code.co_filename == "<agent>":
            agent_lineno = current.tb_lineno
        current = current.tb_next

    if agent_lineno == 0:
        return 0, ""
    line_text = linecache.getline("<agent>", agent_lineno).rstrip()
    return agent_lineno, line_text


def _is_docstring(statement: ast.stmt) -> bool:
    """Whether this statement, placed first in a body, becomes its ``__doc__``."""

    if not isinstance(statement, ast.Expr):
        return False
    if not isinstance(statement.value, ast.Constant):
        return False
    return isinstance(statement.value.value, str)


def _track_line_statement(statement: ast.stmt) -> ast.stmt:
    """Build ``__track_line__(<statement's line>)`` located at that statement."""

    track_call = ast.Expr(
        value=ast.Call(
            func=ast.Name(id="__track_line__", ctx=ast.Load()),
            args=[ast.Constant(value=statement.lineno)],
            keywords=[],
        )
    )
    ast.copy_location(track_call, statement)
    ast.fix_missing_locations(track_call)
    return track_call


def _is_statement_body(value: object) -> TypeGuard[list[ast.stmt]]:
    """Whether one AST field is an executable statement sequence."""

    return isinstance(value, list) and all(isinstance(item, ast.stmt) for item in value)


def _inject_line_tracking(body: list[ast.stmt]) -> list[ast.stmt]:
    """Precede every statement of one body with its own line marker.

    A leading docstring stays first: Python fills ``__doc__`` only from a body's
    first statement, and an Agent-defined function's docstring is read back as
    its observed ``documentation_summary``.
    """

    docstring = body[:1] if body and _is_docstring(body[0]) else []
    injected: list[ast.stmt] = []
    for statement in body[len(docstring) :]:
        injected.append(_track_line_statement(statement))
        injected.append(statement)
    return [*docstring, *injected]


class _AssertionTrackingInjector(ast.NodeTransformer):
    """Record reached assertions without evaluating their condition or message."""

    def visit_Assert(self, node: ast.Assert) -> list[ast.stmt]:
        marker = ast.If(
            test=ast.Name(id="__debug__", ctx=ast.Load()),
            body=[
                ast.Expr(
                    value=ast.Call(
                        func=ast.Name(id="__perdura_assert__", ctx=ast.Load()),
                        args=[],
                        keywords=[],
                    )
                )
            ],
            orelse=[],
        )
        return [ast.copy_location(marker, node), node]


class _AssertionMarker(KernelBoundIdentity):
    """Persist the marker as a kernel symbol, never as live process resources."""

    kernel_binding_path: KernelBindingPath = ("__perdura_assert__",)

    def __init__(self, ctx: SandboxProcessContext) -> None:
        self._ctx = ctx

    def __call__(self) -> None:
        self._ctx.step_assert_executed = True


class _LineTrackingInjector(ast.NodeTransformer):
    """Inject __track_line__(lineno) before each statement this Step executes.

    The marker is what attributes a tool call and an output chunk to the line
    that produced it, so it follows the statements rather than the module's top
    level: a call written inside a `with`, `for`, `if` or `try` body belongs to
    that call's own line, not to the line the enclosing block opens on.

    Descent stops at any nested function or class, exactly as
    `_ReturnToSignalTransformer` does. Their bodies run under whichever Step
    calls them, while their line numbers belong to the Step that compiled them,
    so a marker inside one would report a line of another Step's source. A call
    an Agent-defined helper issues therefore keeps the line of the statement
    that called the helper.
    """

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        return node

    def visit_AsyncFunctionDef(
        self, node: ast.AsyncFunctionDef
    ) -> ast.AsyncFunctionDef:
        return node

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.ClassDef:
        return node

    def generic_visit(self, node: ast.AST) -> ast.AST:
        descended = super().generic_visit(node)
        for field_name, field_value in ast.iter_fields(descended):
            if not _is_statement_body(field_value):
                continue
            setattr(descended, field_name, _inject_line_tracking(field_value))
        return descended


def _step_has_unread_output(ctx: SandboxProcessContext) -> bool:
    """Whether this Step has printed or shown anything up to this moment.

    Both are the sandbox's own record of the Step: the one text accumulator
    its stdout and stderr share, which is the text the Agent is shown, and the
    count of show operations it issued to the Host. Text is counted from where
    the block began, so a warning the runtime wrote about the submitted source
    does not hold the return of the block it warns about.
    """
    output = ctx.current_output_buf
    wrote_text = isinstance(output, PrintWriter) and output.block_wrote_text
    return wrote_text or ctx.step_show_operations > 0


def _make_finish_factory(
    ctx: SandboxProcessContext,
    *,
    waits_for_step_output: bool,
) -> Callable[[AgentReturnValue], _FinishSignal | _ReturnNotTakenSignal]:
    """Build the callable a rewritten `return` raises.

    A module has no return channel, so the step body's `return` has to become
    something a module can do. Recording happens as the signal is built, which
    is one expression inside the `raise` the Agent wrote: an `except
    BaseException` around it can suppress the unwind, but the verdict is
    already outside the namespace by then.

    For an Agent Step the return is decided here, as it is reached: a Step
    that has printed or shown something ends its return as not taken, because
    a Step that finishes its Task delivers that output to no later Step. The
    line is the one `__track_line__` recorded for the `return` statement.
    """

    def __perdura_finish__(
        payload: AgentReturnValue,
    ) -> _FinishSignal | _ReturnNotTakenSignal:
        if waits_for_step_output and _step_has_unread_output(ctx):
            line = ctx.current_line
            unread_output = ReturnNotTaken(reason=ReturnNotTakenReason.UNREAD_OUTPUT)
            ctx.step_verdict = RecordedStepVerdict(
                kind=StepVerdictKind.RETURN_NOT_TAKEN,
                payload=payload,
                line=line,
                not_taken=unread_output,
            )
            return _ReturnNotTakenSignal(payload, line, unread_output)
        ctx.step_verdict = RecordedStepVerdict(
            kind=StepVerdictKind.FINISH, payload=payload
        )
        return _FinishSignal(payload)

    return __perdura_finish__


def _make_return_not_taken_factory(
    ctx: SandboxProcessContext,
) -> Callable[[AgentReturnValue, int, int], _ReturnNotTakenSignal]:
    """Build the callable a `return` that may not be taken raises.

    The same recording discipline as the finish factory: the verdict is written
    outside the namespace as the signal is built, inside the `raise` the Agent's
    own statement became. Why this return is not taken was read from the tree
    before the block ran; the rewrite names which of the block's returns this
    one is, and the cause is read back here, not derived again.
    """

    def __perdura_return_not_taken__(
        payload: AgentReturnValue, line: int, return_index: int
    ) -> _ReturnNotTakenSignal:
        not_taken = ctx.step_return_refusals[return_index]
        if _step_has_unread_output(ctx):
            not_taken = not_taken.model_copy(
                update={
                    "additional": (
                        *not_taken.additional,
                        ReturnNotTaken(reason=ReturnNotTakenReason.UNREAD_OUTPUT),
                    )
                }
            )
        ctx.step_verdict = RecordedStepVerdict(
            kind=StepVerdictKind.RETURN_NOT_TAKEN,
            payload=payload,
            line=line,
            not_taken=not_taken,
        )
        return _ReturnNotTakenSignal(payload, line, not_taken)

    return __perdura_return_not_taken__


class _ReturnToSignalTransformer(ast.NodeTransformer):
    """Raise every top-level `return`, recording the verdict as it is built.

    Descent stops at any nested function or class: a `return` the agent wrote
    inside its own helper is that helper's return, not the step's.
    """

    def visit_Return(self, node: ast.Return) -> ast.stmt:
        value = node.value if node.value is not None else ast.Constant(value=None)
        raised = ast.Raise(
            exc=ast.Call(
                func=ast.Name(id=_AGENT_FINISH_FACTORY, ctx=ast.Load()),
                args=[value],
                keywords=[],
            ),
            cause=None,
        )
        return ast.copy_location(raised, node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        return node

    def visit_AsyncFunctionDef(
        self, node: ast.AsyncFunctionDef
    ) -> ast.AsyncFunctionDef:
        return node

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.ClassDef:
        return node


class _ReturnNotTakenTransformer(_ReturnToSignalTransformer):
    """Rewrite each Step return according to its canonical verdict.

    A refused return still evaluates its value and carries its source line and
    recorded refusal index. An admissible final return uses the finish rewrite,
    even when another branch contains a refused return. Nested functions and
    classes keep their own returns.
    """

    def __init__(self, return_indices: Mapping[ast.Return, int]) -> None:
        self._return_indices = return_indices

    def visit_Return(self, node: ast.Return) -> ast.stmt:
        return_index = self._return_indices.get(node)
        if return_index is None:
            return super().visit_Return(node)
        value = node.value if node.value is not None else ast.Constant(value=None)
        raised = ast.Raise(
            exc=ast.Call(
                func=ast.Name(id=_AGENT_RETURN_NOT_TAKEN_FACTORY, ctx=ast.Load()),
                args=[
                    value,
                    ast.Constant(value=node.lineno),
                    ast.Constant(value=return_index),
                ],
                keywords=[],
            ),
            cause=None,
        )
        return ast.copy_location(raised, node)


_COMPILE_FLAGS = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT


# Pipeline of AST transformers applied in order during _exec_block().
# _LineTrackingInjector MUST come before the return rewrite so that
# line-tracking call injections happen before return→raise rewrites alter
# statement structure and potentially shift line numbers. The last stage is
# where the return's shape is settled: a return whose value may not be taken
# fails the Step at its line. One whose value may be taken is rewritten to the
# finish factory, which for an Agent Step still holds it, as it is reached,
# when the Step has printed or shown something.
def _ast_transformers(
    return_refusals: Mapping[ast.Return, ReturnNotTaken],
) -> tuple[ast.NodeTransformer, ...]:
    return (
        _LineTrackingInjector(),
        _AssertionTrackingInjector(),
        _ReturnNotTakenTransformer(
            {node: index for index, node in enumerate(return_refusals)}
        )
        if return_refusals
        else _ReturnToSignalTransformer(),
    )


_AGENT_FINISH_FACTORY = "__perdura_finish__"
_AGENT_RETURN_NOT_TAKEN_FACTORY = "__perdura_return_not_taken__"


def _parse_agent_code(
    code: str,
) -> tuple[ast.Module | None, str | None, int | None, str, tuple[ParseWarning, ...]]:
    parsed = parse_agent_code(code)
    return (
        parsed.tree,
        parsed.error,
        parsed.error_line,
        parsed.canonical_code,
        parsed.warnings,
    )


def _evaluate_compiled_agent(
    compiled: types.CodeType,
    namespace: dict[str, Any],
) -> object:  # Type-boundary rationale: compiled sandbox code reads and writes the dynamic agent namespace
    evaluator = builtins.__dict__["eval"]
    if not callable(evaluator):
        raise TypeError("sandbox compiled-code evaluator is not callable")
    return evaluator(compiled, namespace)


@asynccontextmanager
async def _agent_exec_scope(ctx: SandboxProcessContext):
    previous = ctx.in_agent_exec
    ctx.in_agent_exec = True
    try:
        with (
            armed_deadline_stop(ctx),
            recording_unawaited_calls(ctx.step_unawaited_calls),
        ):
            if ctx.patch.get("execution_mode") == "code":
                task_scope = managed_code_tasks()
                async with task_scope:
                    yield
            else:
                yield
    finally:
        ctx.in_agent_exec = previous


async def _exec_block(
    ctx: SandboxProcessContext,
    tree: ast.Module,
    ns: dict[str, Any],
    *,
    return_refusals: Mapping[ast.Return, ReturnNotTaken],
) -> None:  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    """Compile and execute one AST block, supporting top-level await.

    Uses PyCF_ALLOW_TOP_LEVEL_AWAIT so the agent can write:
        result = await web.request("GET", url)

    The body executes as a module with the live namespace as its globals, so
    every top-level binding stores through ``ns.__setitem__`` — where
    durable state is accounted for.

    A body that returns raises the finish signal, having recorded its verdict
    on the way. A body whose return may not be taken raises the
    not-taken signal at that return instead, after everything before it ran. A
    body that simply ends leaves the recorded verdict, if any, for the caller to
    report.
    """
    ctx.step_return_refusals = tuple(return_refusals.values())
    transformed: ast.Module = tree
    for transformer in _ast_transformers(return_refusals):
        transformed = transformer.visit(
            transformed
        )  # Type-boundary rationale: NodeTransformer.visit returns AST; concrete subclass always returns Module here
    ast.fix_missing_locations(transformed)
    compiled = compile(transformed, AGENT_CODE_FILENAME, "exec", flags=_COMPILE_FLAGS)
    async with _agent_exec_scope(ctx):
        coro = _evaluate_compiled_agent(compiled, ns)
        if inspect.isawaitable(coro):
            await coro
        elif coro is not None:
            raise TypeError(
                "sandbox agent block evaluated to a non-awaitable value "
                f"value_type={type(coro).__name__}"
            )


def _step_text_output(ctx: SandboxProcessContext) -> str:
    output = ctx.current_output_buf
    if isinstance(output, PrintWriter):
        return output.finish()
    return ""


def _emit_normal(
    ctx: SandboxProcessContext,
    seq: int,
    ns: dict[
        str, Any
    ],  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    max_var_value_len: int,
    tool_maps: ToolMaps,
    tool_calls: list[
        dict[str, Any]
    ],  # Type-boundary rationale: JSON-serialisable ToolCallRecord payloads crossing ZMQ
) -> None:
    """Write normal-exit exec_result and persist task-owned durable namespace state."""
    _sync_fn_registrations(ns, ctx, tool_maps)
    if isinstance(ns, _SandboxNS):
        ns.drain_module_changes()

    memory_report = _flush_variable_memory_guard(ns, ctx)
    if memory_report is not None and memory_report.hard_exceeded:
        _write_msg(
            ctx,
            {
                "type": "exec_result",
                "seq": seq,
                "exit": "failure",
                "reason": _memory_limit_reason(memory_report),
                "failed_code": None,
                "preceding_code": None,
                "failed_line": None,
                "tool_calls": tool_calls,
                "file_writes": ctx.resolved_step_file_writes(),
                "file_reads": ctx.resolved_step_file_reads(),
                "workdir_delta": ctx.resolved_step_workdir_delta(),
                "resource_usage": step_resource_usage(ctx),
                "text_output": _step_text_output(ctx),
            },
        )
        return
    _write_msg(
        ctx,
        {
            "type": "exec_result",
            "seq": seq,
            "exit": "normal",
            "tool_calls": tool_calls,
            "file_writes": ctx.resolved_step_file_writes(),
            "file_reads": ctx.resolved_step_file_reads(),
            "workdir_delta": ctx.resolved_step_workdir_delta(),
            "resource_usage": step_resource_usage(ctx),
            "text_output": _step_text_output(ctx),
        },
    )


def _emit_finish(
    ctx: SandboxProcessContext,
    seq: int,
    payload: AgentReturnValue,
    ns: dict[
        str, Any
    ],  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    max_var_value_len: int,
    tool_calls: list[
        dict[str, Any]
    ],  # Type-boundary rationale: JSON-serialisable ToolCallRecord payloads crossing ZMQ
) -> None:
    """Serialize and send a finish exec_result message via SHM."""
    memory_report = _flush_variable_memory_guard(ns, ctx)
    if memory_report is not None and memory_report.hard_exceeded:
        _write_msg(
            ctx,
            {
                "type": "exec_result",
                "seq": seq,
                "exit": "failure",
                "reason": _memory_limit_reason(memory_report),
                "failed_code": None,
                "preceding_code": None,
                "failed_line": None,
                "tool_calls": tool_calls,
                "file_writes": ctx.resolved_step_file_writes(),
                "file_reads": ctx.resolved_step_file_reads(),
                "workdir_delta": ctx.resolved_step_workdir_delta(),
                "resource_usage": step_resource_usage(ctx),
                "text_output": _step_text_output(ctx),
            },
        )
        return
    returned_handle = (
        HandleResultRef(
            handle_type=type(payload).__name__,
            identity=tuple(
                HandleIdentityField(
                    name=name,
                    value=validate_json_value(
                        value, location="sandbox.return_handle.identity"
                    ),
                )
                for name, value in payload.identity_data().items()
            ),
        )
        if isinstance(payload, BaseHandle)
        else None
    )
    payload_shm_uid = (
        _shm_put_python_value_impl(ctx, payload, purpose="finish_payload")
        if returned_handle is None
        else None
    )
    value_excerpt = build_value_excerpt(payload, VALUE_EXCERPT_CHARS)
    try:
        public_projection = project_python_value(
            payload,
            fallback_excerpt=value_excerpt,
        )
    except Exception as error:
        # The return value remains available through its private SHM transfer;
        # a projection failure must not suppress the terminal exec_result.
        logger.warning(
            "sandbox return-value projection failed; sending bounded excerpt "
            "instead | type={} error={}",
            type(error).__name__,
            error,
        )
        public_projection = PythonValuePublicProjection(
            value=value_excerpt,
            mode=PythonValueProjectionMode.EXCERPT,
        )
    _write_msg(
        ctx,
        {
            "type": "exec_result",
            "seq": seq,
            "exit": "finish",
            "payload_shm_uid": payload_shm_uid,
            "return_handle": None
            if returned_handle is None
            else returned_handle.model_dump(mode="json"),
            "returned_string": payload if isinstance(payload, str) else None,
            # Taken here, on the live object: once it is a durable value graph
            # the Host can no longer describe it.
            "return_value_excerpt": value_excerpt,
            "return_value_projection": public_projection.model_dump(mode="json"),
            "tool_calls": tool_calls,
            "file_writes": ctx.resolved_step_file_writes(),
            "file_reads": ctx.resolved_step_file_reads(),
            "workdir_delta": ctx.resolved_step_workdir_delta(),
            "resource_usage": step_resource_usage(ctx),
            "text_output": _step_text_output(ctx),
        },
    )


def _emit_suspend(
    ctx: SandboxProcessContext,
    seq: int,
    ns: dict[
        str, Any
    ],  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    max_var_value_len: int,
    tool_maps: ToolMaps,
    tool_calls: list[
        dict[str, Any]
    ],  # Type-boundary rationale: JSON-serialisable ToolCallRecord payloads crossing ZMQ
    *,
    swallowed: bool,
    not_ready_handle: PendingHandleReference | None = None,
) -> None:
    """Write suspend-exit exec_result — locals changes before suspend() are kept.

    ``not_ready_handle`` is unused: get() never parks. The field stays on the
    exec_result payload so historical Step reports remain readable.
    """
    _sync_fn_registrations(ns, ctx, tool_maps)
    if isinstance(ns, _SandboxNS):
        ns.drain_module_changes()
    memory_report = _flush_variable_memory_guard(ns, ctx)
    if memory_report is not None and memory_report.hard_exceeded:
        _write_msg(
            ctx,
            {
                "type": "exec_result",
                "seq": seq,
                "exit": "failure",
                "reason": _memory_limit_reason(memory_report),
                "failed_code": None,
                "preceding_code": None,
                "failed_line": None,
                "tool_calls": tool_calls,
                "file_writes": ctx.resolved_step_file_writes(),
                "file_reads": ctx.resolved_step_file_reads(),
                "workdir_delta": ctx.resolved_step_workdir_delta(),
                "resource_usage": step_resource_usage(ctx),
                "text_output": _step_text_output(ctx),
            },
        )
        return
    _write_msg(
        ctx,
        {
            "type": "exec_result",
            "seq": seq,
            "exit": "suspend",
            "suspend_signal_swallowed": swallowed,
            "awaiting_approval": (
                ctx.step_verdict is not None and ctx.step_verdict.awaiting_approval
            ),
            "timeout_seconds": (
                None if ctx.step_verdict is None else ctx.step_verdict.timeout_seconds
            ),
            "not_ready_handle": (
                None
                if not_ready_handle is None
                else not_ready_handle.model_dump(mode="json")
            ),
            "tool_calls": tool_calls,
            "file_writes": ctx.resolved_step_file_writes(),
            "file_reads": ctx.resolved_step_file_reads(),
            "workdir_delta": ctx.resolved_step_workdir_delta(),
            "resource_usage": step_resource_usage(ctx),
            "text_output": _step_text_output(ctx),
        },
    )


def _make_track_line(ctx: SandboxProcessContext) -> Callable[[int], None]:
    """Build the __track_line__ callable injected into the sandbox namespace.

    Each call updates ctx.current_line so the output buffer can record which
    source line produced each output chunk.
    """

    def __track_line__(lineno: int) -> None:
        ctx.current_line = lineno
        raise_pending_deadline_stop(ctx)

    return __track_line__


def _is_suspend_signal(exc: BaseException) -> bool:
    return isinstance(exc, SuspendSignal)


def _is_runtime_requested_cancellation(exc: BaseException) -> bool:
    """Whether `exc` is the runtime cancelling this Step's execution task.

    Agent code can raise or await its way into a CancelledError of its own;
    only the runtime's `cancel()` leaves the running task a pending request.
    """

    if not isinstance(exc, asyncio.CancelledError):
        return False
    running = asyncio.current_task()
    return running is not None and running.cancelling() > 0


def _syscall_refusal_sentence(exc: BaseException, line_text: str) -> str | None:
    """The boundary's answer for an EPERM whose operation it does not admit.

    Two observations resolve the operation because one of them cannot: a
    C-implemented callable such as `os.utime` raises without contributing a
    traceback frame, so the innermost frame names only Python-level operations
    and the Agent's own failing line carries the rest.
    """

    if not isinstance(exc, OSError) or exc.errno != errno.EPERM:
        return None
    operation = operation_at_raise_site(exc) or operation_named_in(line_text)
    if operation is None:
        return None
    return explain_syscall_refusal(operation)


def _expected_failure_sentence(exc: BaseException) -> str | None:
    """The Agent sentence `exc` states, when it is an expected failure.

    An `OperationFailure` carries its SyscallError, whose producer stated the
    sentence (`expected`); any other exception states itself through the
    `ExpectedFailure` protocol. An unexpected exception answers `None`.
    """

    if isinstance(exc, OperationFailure):
        return exc.error.agent_sentence if exc.error.expected else None
    return expected_failure_sentence(exc)


@runtime_checkable
class _KernelNameQuery(Protocol):
    def binds_kernel_name(self, name: str) -> bool: ...
    def shadowed_runtime_names(self) -> dict[str, object]: ...


def _missing_module_sentence(
    exc: BaseException, ns: Mapping[str, object]
) -> str | None:
    """What to do about a missing top-level module.

    A name the runtime already binds is used directly. A missing top-level
    module otherwise states nothing beyond the exception itself: the module
    name does not determine a package. A dotted name is a submodule of a
    package that is present.
    """

    if not isinstance(exc, ModuleNotFoundError) or not exc.name or "." in exc.name:
        return None
    if isinstance(ns, _KernelNameQuery) and ns.binds_kernel_name(exc.name):
        return (
            f"{exc.name} is already bound by the runtime; use {exc.name} and its "
            "submodules directly, without import."
        )
    return None


def _shadowed_runtime_name_sentence(
    exc: BaseException, line_text: str, ns: Mapping[str, object]
) -> str | None:
    """Name the Agent variable that hides a runtime name the failing line used.

    An attribute error on the shadowing value, or a type error on a line that
    names a shadowed runtime name, is the way a hidden capability shows itself.
    """

    if not isinstance(exc, (AttributeError, TypeError)):
        return None
    if not isinstance(ns, _KernelNameQuery):
        return None
    used = [
        name
        for name, value in ns.shadowed_runtime_names().items()
        if re.search(rf"(?<![\w.]){re.escape(name)}(?!\w)", line_text)
        and (not isinstance(exc, AttributeError) or value is exc.obj)
    ]
    if not used:
        return None
    return " ".join(
        f"{name} is a variable of yours that hides the runtime {name}: "
        f"run `del {name}` to use the runtime {name} again, or give your "
        "variable a different name."
        for name in used
    )


def _newly_shadowed_name_notes(ns: Mapping[str, object]) -> Callable[[], str]:
    """One factual line per runtime name this Step leaves newly shadowed.

    The baseline is taken now, at Step start; the lines are read when the
    Step's text output is finished, so they describe the Step's end state.
    Restoring a name needs no line. The lines ride the Step's text output,
    the channel the runtime already uses for what the Step's execution said.
    """

    if not isinstance(ns, _KernelNameQuery):
        return lambda: ""
    before = frozenset(ns.shadowed_runtime_names())

    def notes() -> str:
        return "\n".join(
            f"`{name}` now refers to your value; the runtime `{name}` is "
            f"shadowed until `del {name}`."
            for name in ns.shadowed_runtime_names()
            if name not in before
        )

    return notes


def _failure_reason(
    exc: BaseException, lineno: int, line_text: str, ns: Mapping[str, object]
) -> str:
    location_prefix = f"Line {lineno}: {line_text}\n" if lineno > 0 else ""
    headline = f"{type(exc).__name__}: {exc}"
    sentences = (
        _syscall_refusal_sentence(exc, line_text),
        _missing_module_sentence(exc, ns),
        _shadowed_runtime_name_sentence(exc, line_text, ns),
    )
    suffix = "".join(f"\n{sentence}" for sentence in sentences if sentence is not None)
    return f"{location_prefix}{headline}{suffix}"


def _validation_failure_reason(
    exc: ToolArgumentBindingError, lineno: int, line_text: str
) -> str:
    """The wire-message ``reason`` for an uncaught tool argument-binding error.

    Human-readable and still sent for diagnostics, but not the field a
    downstream consumer parses: ``process_ipc`` reads the structured
    ``validation_tool``/``validation_signature`` fields carried beside this
    text instead (MBX-014).
    """

    location_prefix = f"Line {lineno}: {line_text}\n" if lineno > 0 else ""
    return f"{location_prefix}{exc.binding_message}"


def _host_traceback(exc: BaseException) -> str:
    """Render the maintainer-only traceback retained in host diagnostics."""

    return "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__)
    ).strip()


def _emit_failure_result(
    ctx: SandboxProcessContext,
    *,
    seq: int,
    ns: dict[str, Any],
    max_var_value_len: int,
    failed_code: str,
    reason: str,
    failed_line: int | None,
    tool_calls: list[dict[str, Any]],
    run_failure: bool = False,
    return_not_taken: ReturnNotTaken | None = None,
    return_contract_refused: bool = False,
    validation_tool: str | None = None,
    validation_signature: str | None = None,
    failure_sentence: str | None = None,
    failure_stated: bool = False,
    failure_code: str | None = None,
    exception_type: str | None = None,
    deadline_stop: bool = False,
    code_decision: CodeDecisionRequest | None = None,
) -> None:
    _write_msg(
        ctx,
        {
            "type": "exec_result",
            "seq": seq,
            "exit": "failure",
            "reason": reason,
            "run_failure": run_failure,
            # A returned value the Task's return contract refused: the host
            # names it by location so a guide need not parse the reason.
            "return_contract_refused": return_contract_refused,
            # Set only for an uncaught ToolArgumentBindingError: the callable
            # and its real signature, carried as their own structured fields
            # rather than glued into `reason`, so process_ipc can classify
            # this failure as ErrorCategory.INPUT_VALIDATION and build a clean
            # agent_sentence without parsing prose (MBX-014).
            "validation_tool": validation_tool,
            "validation_signature": validation_signature,
            # Set only for an expected failure: the sentence its producer stated,
            # and whether a reported tool result row already states it (the
            # invocation marked this exact exception object), so no report need
            # repeat it.
            "code_decision": None
            if code_decision is None
            else code_decision.model_dump(mode="json"),
            "failure_sentence": failure_sentence,
            "failure_stated": failure_sentence is not None and failure_stated,
            # Set only when the raise is a typed operation failure: the code of
            # its SyscallError, so the host records why without reading prose.
            "failure_code": failure_code,
            # Set only when the Agent's own code raised uncaught: the class
            # name of what it raised, so the host compares two failures by
            # their kind without reading the message in `reason`.
            "exception_type": exception_type,
            # Set only for a `return` that was not taken: which condition it
            # failed and the constructs that decided it. The host leaves the
            # call attribution empty, because the call on the return line
            # succeeded and the failure is not its.
            "return_not_taken": (
                None
                if return_not_taken is None
                else return_not_taken.model_dump(mode="json")
            ),
            # Set only when the block's code was ended by its compute deadline.
            "deadline_stop": deadline_stop,
            "failed_code": failed_code,
            "preceding_code": None,
            "failed_line": failed_line,
            "tool_calls": tool_calls,
            "file_writes": ctx.resolved_step_file_writes(),
            "file_reads": ctx.resolved_step_file_reads(),
            "workdir_delta": ctx.resolved_step_workdir_delta(),
            "resource_usage": step_resource_usage(ctx),
            "text_output": _step_text_output(ctx),
        },
    )


async def _emit_validated_finish(
    ctx: SandboxProcessContext,
    *,
    seq: int,
    payload: AgentReturnValue,
    ns: dict[str, Any],
    max_var_value_len: int,
    failed_code: str,
    submission_kind: SandboxSubmissionKind,
) -> None:
    """Validate what the Agent returned, then report the finish.

    Both the raised signal and a verdict recovered from the record arrive here,
    so a `return` the Agent swallowed is validated exactly like a delivered one.
    """
    if not await _flush_pending_vfs_writes_or_emit_failure(
        ctx,
        seq=seq,
        ns=ns,
        max_var_value_len=max_var_value_len,
        failed_code=failed_code,
    ):
        return
    goal_return = (
        submission_kind is SandboxSubmissionKind.AGENT_STEP
        and ns.get("_goal_return") is True
    )
    shape_refusal = (
        return_shape_refusal(
            returned_none=payload is None,
            contract_excerpt=_contract_excerpt(ns),
        )
        if goal_return
        else None
    )
    if shape_refusal is not None:
        _emit_failure_result(
            ctx,
            seq=seq,
            ns=ns,
            max_var_value_len=max_var_value_len,
            failed_code=failed_code,
            reason=shape_refusal.summary,
            failed_line=None,
            tool_calls=list(ctx._step_tool_calls),
            failure_sentence=shape_refusal.sentence,
            return_contract_refused=True,
        )
        return
    validation_errors, resolved_payload = _validate_inline(payload, ns, ctx)
    if validation_errors:
        _emit_failure_result(
            ctx,
            seq=seq,
            ns=ns,
            max_var_value_len=max_var_value_len,
            failed_code=failed_code,
            reason="Goal validation failed:\n" + "\n".join(validation_errors),
            failed_line=None,
            tool_calls=list(ctx._step_tool_calls),
            return_contract_refused=True,
        )
        return
    _emit_finish(
        ctx,
        seq,
        resolved_payload,
        ns,
        max_var_value_len,
        list(ctx._step_tool_calls),
    )


async def _mint_value_row(
    ctx: SandboxProcessContext,
    *,
    line: int,
    text: str,
) -> bool:
    """Mint the would-be return value as its own `observation.show` Mailbox item.

    The runtime is a second caller of the syscall `show(value)` makes: the host
    stamps the fact with this Operation's id, so the existing audience rule
    admits the one row to this Task. A refusal or a publish failure costs the
    row and nothing else -- the failure the Agent needs is reported without it,
    and its sentence then names no row.
    """
    try:
        await _sys_call(
            ctx,
            "observation.show",
            {"text": value_row_text(line, text)},
        )
    except Exception as error:
        logger.warning(
            "return-not-taken value row was not minted; reporting the failure "
            "without it | line={} error_type={} error={}",
            line,
            type(error).__name__,
            error,
        )
        return False
    return True


async def _emit_return_not_taken(
    ctx: SandboxProcessContext,
    *,
    seq: int,
    payload: AgentReturnValue,
    line: int | None,
    not_taken: ReturnNotTaken | None,
    ns: dict[str, Any],
    max_var_value_len: int,
    failed_code: str,
) -> None:
    """Fail the Step at a `return` that may not be taken, showing its value.

    The block ran, so its effects stand and its writes are flushed like any
    other failure's. The value is what the return would have carried; the
    sentence the Agent reads is built once, here, and travels in the same
    `failure_sentence` field every expected failure uses.
    """
    if line is None or not_taken is None:
        raise ValueError(
            "exec_flow._emit_return_not_taken: a not-taken verdict carries the "
            "line of the return that raised it and the reason it was not taken; "
            f"line={line!r} not_taken={not_taken!r}"
        )
    if not await _flush_pending_vfs_writes_or_emit_failure(
        ctx,
        seq=seq,
        ns=ns,
        max_var_value_len=max_var_value_len,
        failed_code=failed_code,
    ):
        return
    text = python_value_text(payload)
    value_row_minted = await _mint_value_row(ctx, line=line, text=text)
    sentence = return_not_taken_sentence(
        line=line, not_taken=not_taken, value_row_minted=value_row_minted
    )
    shape = return_shape_refusal(
        returned_none=payload is None, contract_excerpt=_contract_excerpt(ns)
    )
    if shape is not None:
        sentence += " Also, " + shape.sentence

    _emit_failure_result(
        ctx,
        seq=seq,
        ns=ns,
        max_var_value_len=max_var_value_len,
        failed_code=failed_code,
        reason=return_not_taken_summary(line, not_taken.reason),
        failed_line=line,
        tool_calls=list(ctx._step_tool_calls),
        failure_sentence=sentence,
        return_not_taken=not_taken,
    )


async def _flush_then_emit_suspend(
    ctx: SandboxProcessContext,
    *,
    seq: int,
    ns: dict[str, Any],
    max_var_value_len: int,
    failed_code: str,
    tool_maps: ToolMaps,
    tool_calls: list[dict[str, Any]],
    swallowed: bool,
    not_ready_handle: PendingHandleReference | None = None,
) -> bool:
    if not await _flush_pending_vfs_writes_or_emit_failure(
        ctx,
        seq=seq,
        ns=ns,
        max_var_value_len=max_var_value_len,
        failed_code=failed_code,
    ):
        return False
    _emit_suspend(
        ctx,
        seq,
        ns,
        max_var_value_len,
        tool_maps,
        tool_calls,
        swallowed=swallowed,
        not_ready_handle=not_ready_handle,
    )
    return True


def _prepare_step_runtime(
    msg: dict[
        str, Any
    ],  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    ns: dict[str, Any],
    ctx: SandboxProcessContext,
) -> _StepRuntimeContext:
    seq: int = msg["seq"]
    code: str = msg["code"]
    # line_offset: 1-based global line where this step's code starts.
    # When > 1, AST line numbers are shifted so tracebacks report global lines.
    line_offset: int = int(msg.get("line_offset", 1))
    raw_trace_context = msg.get("trace_context")
    ctx.trace_context = (
        raw_trace_context if isinstance(raw_trace_context, str) else None
    )
    max_var_value_len: int = int(ctx.patch["max_var_value_len"])

    if isinstance(ns, _SandboxNS):
        ns._current_step = seq

    # Reset per-step collectors
    ctx.step_assert_executed = False
    ctx._step_tool_calls = []
    ctx.begin_step_file_ledger()
    ctx.begin_step_unawaited_calls()
    ctx._step_file_reads = []
    ctx._step_workdir_delta = None
    ctx._step_variable_set_count = 0
    ctx._step_variable_delete_count = 0
    ctx._step_variable_touched_names = set()
    ctx._step_rusage_baseline = resource_usage_snapshot()

    dedented = textwrap.dedent(code)
    raw_step_id = msg.get("submission_token")
    if not isinstance(raw_step_id, str) or raw_step_id.strip() == "":
        raise ValueError(
            "exec_flow._prepare_step_runtime: exec IPC requires a submission "
            f"token; actual={raw_step_id!r} seq={seq}"
        )
    raw_first_ordinal = msg.get("first_operation_ordinal")
    if (
        type(raw_first_ordinal) is not int
        or raw_first_ordinal != FIRST_SANDBOX_OPERATION_ORDINAL
    ):
        raise ValueError(
            "exec_flow._prepare_step_runtime: first sandbox operation must follow "
            "the committed decision operation; "
            f"expected={FIRST_SANDBOX_OPERATION_ORDINAL} "
            f"actual={raw_first_ordinal!r} "
            f"step_id={raw_step_id!r}"
        )
    ctx.begin_step_identity(
        step_id=StepId(raw_step_id),
        step_index=StepSeq(seq),
        first_operation_ordinal=raw_first_ordinal,
    )
    raw_deadline_at = msg.get("deadline_at")
    if not isinstance(raw_deadline_at, int | float) or raw_deadline_at <= 0:
        raise ValueError(
            "exec_flow._prepare_step_runtime: exec IPC requires positive "
            f"deadline_at; actual={raw_deadline_at!r} step_id={raw_step_id!r}"
        )
    ctx.current_deadline_at = float(raw_deadline_at)
    raw_kill_at = msg.get("kill_at")
    if not isinstance(raw_kill_at, int | float) or raw_kill_at < raw_deadline_at:
        raise ValueError(
            "exec_flow._prepare_step_runtime: exec IPC requires kill_at at or "
            f"after deadline_at; actual={raw_kill_at!r} "
            f"deadline_at={raw_deadline_at!r} step_id={raw_step_id!r}"
        )
    ctx.current_kill_at = float(raw_kill_at)
    raw_spool_path = msg.get("text_output_spool")
    if not isinstance(raw_spool_path, str) or raw_spool_path.strip() == "":
        raise ValueError(
            "exec_flow._prepare_step_runtime: exec IPC requires a relative text "
            f"output spool path; actual={raw_spool_path!r} step_id={raw_step_id!r}"
        )
    relative_spool = Path(raw_spool_path)
    if relative_spool.is_absolute() or ".." in relative_spool.parts:
        raise ValueError(
            "exec_flow._prepare_step_runtime: text output spool must remain in "
            "the runtime-artifacts root; "
            f"actual={raw_spool_path!r} step_id={raw_step_id!r}"
        )
    text_accumulator = StepTextAccumulator(
        spool_path=Path(ctx.runtime_artifacts_root) / relative_spool,
        closing_notes=_newly_shadowed_name_notes(ns),
    )
    stdout_buf = PrintWriter(accumulator=text_accumulator)
    stderr_buf = PrintWriter(accumulator=text_accumulator)
    ctx.current_output_buf = stdout_buf

    return _StepRuntimeContext(
        seq=seq,
        dedented_code=dedented,
        line_offset=line_offset,
        max_var_value_len=max_var_value_len,
        stdout_buf=stdout_buf,
        stderr_buf=stderr_buf,
        submission_kind=_submission_kind(msg, raw_step_id),
    )


def _emit_prepare_failure(
    ctx: SandboxProcessContext,
    *,
    msg: dict[str, Any],
    ns: dict[str, Any],
    error: BaseException,
) -> None:
    """Write the same exec_result a later exec fault uses, before Host wait."""

    raw_seq = msg.get("seq")
    if type(raw_seq) is int:
        seq = raw_seq
    else:
        seq = 0
    raw_code = msg.get("code")
    raw_limit = ctx.patch.get("max_var_value_len")
    if type(raw_limit) is int:
        max_var_value_len = raw_limit
    else:
        max_var_value_len = 0
    _emit_failure_result(
        ctx,
        seq=seq,
        ns=ns,
        max_var_value_len=max_var_value_len,
        failed_code=raw_code if isinstance(raw_code, str) else "",
        reason=str(error) or type(error).__name__,
        failed_line=None,
        tool_calls=[],
    )


def _submission_kind(
    msg: dict[
        str, Any
    ],  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    submission_token: str,
) -> SandboxSubmissionKind:
    """What kind of submission this exec carries, as the host declared it.

    Required and validated rather than defaulted: a missing or unknown kind is
    a protocol error the host caused, and defaulting it to `AGENT_STEP` would
    silently apply a Step-body rule to a check script or a Code Resource
    program -- the exact knowledge this field exists to stop dropping at the
    process boundary.
    """

    raw = msg.get("submission_kind")
    try:
        return SandboxSubmissionKind(raw)
    except ValueError:
        raise ValueError(
            "exec_flow._prepare_step_runtime: exec IPC requires a declared "
            f"submission kind; actual={raw!r} submission_token={submission_token!r} "
            f"expected={[kind.value for kind in SandboxSubmissionKind]}"
        ) from None


def _install_step_instrumentation(
    ns: dict[str, Any],
    ctx: SandboxProcessContext,
    submission_kind: SandboxSubmissionKind,
) -> None:
    # Only an Agent Step's return waits for the Step's output; a check script
    # and a Code Resource program finish on their own `return`.
    finish_factory = _make_finish_factory(
        ctx,
        waits_for_step_output=submission_kind is SandboxSubmissionKind.AGENT_STEP,
    )
    if isinstance(ns, _SandboxNS):
        if submission_kind is SandboxSubmissionKind.CODE_RESOURCE:
            ns.update_kernel("NeedsDecision", NeedsDecision)

            async def handoff(workspace_context_id: str, instruction: str) -> str:
                result = await _sys_call(
                    ctx,
                    str(WORKSPACE_HANDOFF_SYSCALL),
                    {
                        "workspace_context_id": workspace_context_id,
                        "instruction": instruction,
                    },
                )
                if not isinstance(result, str) or not result:
                    raise ValueError("Workspace handoff did not return a message ID")
                return result

            async def history(
                *,
                limit: int = 20,
                step_seq: int | None = None,
                before: str | None = None,
            ):
                return await _sys_call(
                    ctx,
                    str(ContextHostOperation.HISTORY),
                    {
                        "context_id": ctx.context_id,
                        "limit": limit,
                        "step_seq": step_seq,
                        "before": before,
                    },
                )

            ns.update_kernel("handoff", handoff)
            ns.update_kernel("task", types.SimpleNamespace(history=history))
            ns.update_kernel("events", native_code_events(ctx))
        ns.update_kernel("_FinishSignal", _FinishSignal)
        ns.update_kernel(_AGENT_FINISH_FACTORY, finish_factory)
        ns.update_kernel(
            _AGENT_RETURN_NOT_TAKEN_FACTORY, _make_return_not_taken_factory(ctx)
        )
        ns.update_kernel("__track_line__", _make_track_line(ctx))
        return

    ns["_FinishSignal"] = _FinishSignal
    ns[_AGENT_FINISH_FACTORY] = finish_factory
    ns[_AGENT_RETURN_NOT_TAKEN_FACTORY] = _make_return_not_taken_factory(ctx)
    ns["__perdura_assert__"] = _AssertionMarker(ctx)
    ns["__track_line__"] = _make_track_line(ctx)


async def _emit_unawaited_calls_failure(
    ctx: SandboxProcessContext,
    *,
    seq: int,
    ns: dict[str, Any],
    max_var_value_len: int,
    failed_code: str,
) -> bool:
    """Fail a block that ended without an error while a call it made is pending.

    Returns whether the Step's result was written. The call performed
    nothing, so how the block ended -- normally, by return or by suspend --
    is not what happened.
    """
    pending = ctx.step_unawaited_calls.pending()
    if not pending:
        return False
    if await _flush_pending_vfs_writes_or_emit_failure(
        ctx,
        seq=seq,
        ns=ns,
        max_var_value_len=max_var_value_len,
        failed_code=failed_code,
    ):
        _emit_failure_result(
            ctx,
            seq=seq,
            ns=ns,
            max_var_value_len=max_var_value_len,
            failed_code=failed_code,
            reason=UNAWAITED_CALL_SUMMARY,
            failed_line=None,
            tool_calls=list(ctx._step_tool_calls),
            failure_sentence=unawaited_calls_sentence(pending),
        )
    return True


async def _emit_step_end_verdict(
    ctx: SandboxProcessContext,
    *,
    seq: int,
    ns: dict[str, Any],
    max_var_value_len: int,
    tool_maps: ToolMaps,
    failed_code: str,
    submission_kind: SandboxSubmissionKind,
) -> bool:
    """Report how a body that raised nothing ended: continue, or end as recorded.

    A body carrying a verdict but raising nothing caught its own signal. The
    verdict was recorded as it was expressed, so it still holds;
    only the delivery was lost, and that is reported.
    """
    if await _emit_unawaited_calls_failure(
        ctx,
        seq=seq,
        ns=ns,
        max_var_value_len=max_var_value_len,
        failed_code=failed_code,
    ):
        return False
    verdict = ctx.step_verdict
    if verdict is None:
        return await _flush_then_emit_normal(
            ctx,
            seq=seq,
            ns=ns,
            max_var_value_len=max_var_value_len,
            tool_maps=tool_maps,
            failed_code=failed_code,
        )
    if verdict.kind is StepVerdictKind.SUSPEND:
        return await _flush_then_emit_suspend(
            ctx,
            seq=seq,
            ns=ns,
            max_var_value_len=max_var_value_len,
            failed_code=failed_code,
            tool_maps=tool_maps,
            tool_calls=list(ctx._step_tool_calls),
            swallowed=True,
        )
    if verdict.kind is StepVerdictKind.RETURN_NOT_TAKEN:
        await _emit_return_not_taken(
            ctx,
            seq=seq,
            payload=verdict.payload,
            line=verdict.line,
            not_taken=verdict.not_taken,
            ns=ns,
            max_var_value_len=max_var_value_len,
            failed_code=failed_code,
        )
        return True
    await _emit_validated_finish(
        ctx,
        seq=seq,
        payload=verdict.payload,
        ns=ns,
        max_var_value_len=max_var_value_len,
        failed_code=failed_code,
        submission_kind=submission_kind,
    )
    return True


async def _flush_then_emit_normal(
    ctx: SandboxProcessContext,
    *,
    seq: int,
    ns: dict[str, Any],
    max_var_value_len: int,
    tool_maps: ToolMaps,
    failed_code: str,
) -> bool:
    if not await _flush_pending_vfs_writes_or_emit_failure(
        ctx,
        seq=seq,
        ns=ns,
        max_var_value_len=max_var_value_len,
        failed_code=failed_code,
    ):
        return False
    _emit_normal(
        ctx,
        seq,
        ns,
        max_var_value_len,
        tool_maps,
        list(ctx._step_tool_calls),
    )
    return True


def _emit_parse_error_result(
    ctx: SandboxProcessContext,
    *,
    seq: int,
    ns: dict[str, Any],
    max_var_value_len: int,
    dedented_code: str,
    line_offset: int,
    parse_error: str | None,
    parse_error_line: int | None,
) -> None:
    local_lineno = parse_error_line or 1
    global_lineno = local_lineno + line_offset - 1
    _emit_failure_result(
        ctx,
        seq=seq,
        ns=ns,
        max_var_value_len=max_var_value_len,
        failed_code=dedented_code,
        reason=parse_error.replace(
            f"line {local_lineno}",
            f"line {global_lineno}",
            1,
        )
        if parse_error is not None
        else f"SyntaxError at line {global_lineno}: invalid code",
        failed_line=global_lineno,
        tool_calls=list(ctx._step_tool_calls),
    )


async def _handle_compiled_exec_exception(
    exc: BaseException,
    *,
    ctx: SandboxProcessContext,
    ns: dict[str, Any],
    tool_maps: ToolMaps,
    step_ctx: _StepRuntimeContext,
) -> None:
    """The compile/eval path adds only what `compile` itself can raise.

    Every other uncaught exception is one shared answer
    (`_handle_uncaught_exception`), so a failure is worded once whichever
    executor ran the Step.
    """

    if isinstance(exc, SyntaxError):
        global_lineno = (exc.lineno or 1) + step_ctx.line_offset - 1
        _emit_failure_result(
            ctx,
            seq=step_ctx.seq,
            ns=ns,
            max_var_value_len=step_ctx.max_var_value_len,
            failed_code=step_ctx.dedented_code,
            reason=f"SyntaxError at line {global_lineno}: {exc.msg}",
            failed_line=global_lineno,
            tool_calls=list(ctx._step_tool_calls),
        )
        return
    await _handle_uncaught_exception(
        exc, ctx=ctx, ns=ns, tool_maps=tool_maps, step_ctx=step_ctx
    )


async def _handle_uncaught_exception(
    exc: BaseException,
    *,
    ctx: SandboxProcessContext,
    ns: dict[str, Any],
    tool_maps: ToolMaps,
    step_ctx: _StepRuntimeContext,
) -> None:
    """Report how Agent code ended the Step, unless the runtime itself ended it.

    Runtime-owned control flow is a closed set: the `return` signal (caught by
    name before this point), `SuspendSignal`, and the runtime's own
    cancellation. Every other `BaseException` is the Agent's program error and
    is reported like any `Exception`, so the process and its namespace outlive
    it.
    """
    if _is_runtime_requested_cancellation(exc):
        raise
    if _is_suspend_signal(exc):
        if await _emit_unawaited_calls_failure(
            ctx,
            seq=step_ctx.seq,
            ns=ns,
            max_var_value_len=step_ctx.max_var_value_len,
            failed_code=step_ctx.dedented_code,
        ):
            return
        await _flush_then_emit_suspend(
            ctx,
            seq=step_ctx.seq,
            ns=ns,
            max_var_value_len=step_ctx.max_var_value_len,
            failed_code=step_ctx.dedented_code,
            tool_maps=tool_maps,
            tool_calls=list(ctx._step_tool_calls),
            swallowed=False,
        )
        return
    if isinstance(exc, RunFailed):
        if not await _flush_pending_vfs_writes_or_emit_failure(
            ctx,
            seq=step_ctx.seq,
            ns=ns,
            max_var_value_len=step_ctx.max_var_value_len,
            failed_code=step_ctx.dedented_code,
        ):
            return
        _emit_failure_result(
            ctx,
            seq=step_ctx.seq,
            ns=ns,
            max_var_value_len=step_ctx.max_var_value_len,
            failed_code=step_ctx.dedented_code,
            reason=exc.reason,
            failed_line=None,
            tool_calls=list(ctx._step_tool_calls),
            run_failure=True,
            exception_type=type(exc).__name__,
        )
        return
    # Normalizing a caught call to builtin TypeError does not discard the
    # original binding diagnostic when that error escapes the Step.
    binding_error = (
        exc
        if isinstance(exc, ToolArgumentBindingError)
        else exc.__cause__
        if type(exc) is TypeError
        and isinstance(exc.__cause__, ToolArgumentBindingError)
        else None
    )
    if isinstance(binding_error, ToolArgumentBindingError):
        if not await _flush_pending_vfs_writes_or_emit_failure(
            ctx,
            seq=step_ctx.seq,
            ns=ns,
            max_var_value_len=step_ctx.max_var_value_len,
            failed_code=step_ctx.dedented_code,
        ):
            return
        raw_tb = exc.__traceback__
        lineno, line_text = (
            _extract_agent_frame_info(raw_tb, step_ctx.dedented_code)
            if raw_tb is not None
            else (0, "")
        )
        _emit_failure_result(
            ctx,
            seq=step_ctx.seq,
            ns=ns,
            max_var_value_len=step_ctx.max_var_value_len,
            failed_code=step_ctx.dedented_code,
            reason=_validation_failure_reason(binding_error, lineno, line_text),
            failed_line=lineno if lineno > 0 else None,
            tool_calls=list(ctx._step_tool_calls),
            validation_tool=binding_error.tool_name,
            validation_signature=binding_error.signature,
            failure_sentence=binding_error.binding_message,
            exception_type=type(exc).__name__,
        )
        return
    raw_tb = exc.__traceback__
    lineno, line_text = (
        _extract_agent_frame_info(raw_tb, step_ctx.dedented_code)
        if raw_tb is not None
        else (0, "")
    )
    logger.debug(_host_traceback(exc))
    deadline_stop = (
        isinstance(exc, StepDeadlineExceeded)
        and step_ctx.submission_kind is SandboxSubmissionKind.AGENT_STEP
    )
    if isinstance(exc, StepDeadlineExceeded) and ctx.current_kill_at is not None:
        # The code is over; what the runtime still sends for this block is
        # bounded by the kill, not by the deadline the code has just reached.
        ctx.current_deadline_at = ctx.current_kill_at
    if not await _flush_pending_vfs_writes_or_emit_failure(
        ctx,
        seq=step_ctx.seq,
        ns=ns,
        max_var_value_len=step_ctx.max_var_value_len,
        failed_code=step_ctx.dedented_code,
    ):
        return
    _emit_failure_result(
        ctx,
        seq=step_ctx.seq,
        ns=ns,
        max_var_value_len=step_ctx.max_var_value_len,
        failed_code=step_ctx.dedented_code,
        reason=_failure_reason(exc, lineno, line_text, ns),
        failed_line=lineno if lineno > 0 else None,
        tool_calls=list(ctx._step_tool_calls),
        failure_sentence=_expected_failure_sentence(exc),
        failure_stated=failure_was_reported(exc),
        failure_code=exc.error.code if isinstance(exc, OperationFailure) else None,
        exception_type=type(exc).__name__,
        deadline_stop=deadline_stop,
        code_decision=(
            exc.request
            if isinstance(exc, NeedsDecision)
            and step_ctx.submission_kind is SandboxSubmissionKind.CODE_RESOURCE
            else None
        ),
    )


async def _execute_with_compiled_exec(
    ctx: SandboxProcessContext,
    ns: dict[str, Any],
    tool_maps: ToolMaps,
    step_ctx: _StepRuntimeContext,
) -> None:
    """Execute the retained compile/eval runtime path.

    This path is not compatibility glue. It is the sandbox-owned execution
    bridge for syntax/compile cases that cannot use the primary AST executor
    while still needing the same finish/suspend/failure contracts.
    """
    try:
        with redirect_stdout(step_ctx.stdout_buf), redirect_stderr(step_ctx.stderr_buf):
            ctx._current_source_code = step_ctx.dedented_code
            compiled = compile(
                step_ctx.dedented_code,
                AGENT_CODE_FILENAME,
                "exec",
                flags=_COMPILE_FLAGS,
            )
            async with _agent_exec_scope(ctx):
                coro = _evaluate_compiled_agent(compiled, ns)
                if inspect.isawaitable(coro):
                    await coro
                elif coro is not None:
                    raise TypeError(
                        "sandbox compiled agent returned a non-awaitable value "
                        f"value_type={type(coro).__name__}"
                    )
    except _FinishSignal as sig:
        if await _emit_unawaited_calls_failure(
            ctx,
            seq=step_ctx.seq,
            ns=ns,
            max_var_value_len=step_ctx.max_var_value_len,
            failed_code=step_ctx.dedented_code,
        ):
            return
        await _emit_validated_finish(
            ctx,
            seq=step_ctx.seq,
            payload=sig.payload,
            ns=ns,
            max_var_value_len=step_ctx.max_var_value_len,
            failed_code=step_ctx.dedented_code,
            submission_kind=step_ctx.submission_kind,
        )
        return
    except BaseException as exc:
        await _handle_compiled_exec_exception(
            exc,
            ctx=ctx,
            ns=ns,
            tool_maps=tool_maps,
            step_ctx=step_ctx,
        )
        return
    await _emit_step_end_verdict(
        ctx,
        seq=step_ctx.seq,
        ns=ns,
        max_var_value_len=step_ctx.max_var_value_len,
        tool_maps=tool_maps,
        failed_code=step_ctx.dedented_code,
        submission_kind=step_ctx.submission_kind,
    )


async def _execute_with_ast(
    tree: ast.Module,
    ctx: SandboxProcessContext,
    ns: dict[str, Any],
    tool_maps: ToolMaps,
    step_ctx: _StepRuntimeContext,
    source_code: str,
    return_refusals: Mapping[ast.Return, ReturnNotTaken],
) -> None:
    if step_ctx.line_offset > 1:
        ast.increment_lineno(tree, step_ctx.line_offset - 1)
    try:
        with redirect_stdout(step_ctx.stdout_buf), redirect_stderr(step_ctx.stderr_buf):
            ctx._current_source_code = source_code
            await _exec_block(ctx, tree, ns, return_refusals=return_refusals)
    except _ReturnNotTakenSignal as sig:
        await _emit_return_not_taken(
            ctx,
            seq=step_ctx.seq,
            payload=sig.payload,
            line=sig.line,
            not_taken=sig.not_taken,
            ns=ns,
            max_var_value_len=step_ctx.max_var_value_len,
            failed_code=step_ctx.dedented_code,
        )
        return
    except _FinishSignal as sig:
        if await _emit_unawaited_calls_failure(
            ctx,
            seq=step_ctx.seq,
            ns=ns,
            max_var_value_len=step_ctx.max_var_value_len,
            failed_code=step_ctx.dedented_code,
        ):
            return
        await _emit_validated_finish(
            ctx,
            seq=step_ctx.seq,
            payload=sig.payload,
            ns=ns,
            max_var_value_len=step_ctx.max_var_value_len,
            failed_code=step_ctx.dedented_code,
            submission_kind=step_ctx.submission_kind,
        )
        return
    except BaseException as exc:
        await _handle_uncaught_exception(
            exc,
            ctx=ctx,
            ns=ns,
            tool_maps=tool_maps,
            step_ctx=step_ctx,
        )
        return
    await _emit_step_end_verdict(
        ctx,
        seq=step_ctx.seq,
        ns=ns,
        max_var_value_len=step_ctx.max_var_value_len,
        tool_maps=tool_maps,
        failed_code=step_ctx.dedented_code,
        submission_kind=step_ctx.submission_kind,
    )


async def _run_step_flow(
    msg: dict[
        str, Any
    ],  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    ns: dict[
        str, Any
    ],  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    ctx: SandboxProcessContext,
    tool_maps: ToolMaps,
) -> None:
    try:
        step_ctx = _prepare_step_runtime(msg, ns, ctx)
        _install_step_instrumentation(ns, ctx, step_ctx.submission_kind)
    except BaseException as exc:
        if _is_runtime_requested_cancellation(exc):
            raise
        _emit_prepare_failure(ctx, msg=msg, ns=ns, error=exc)
        return

    try:
        # Entropy is an ordinary syscall. The host owns the recorded outcome.
        await refill_entropy_pool(ctx)
        (
            tree,
            parse_error,
            parse_error_line,
            canonical_code,
            parse_warnings,
        ) = _parse_agent_code(step_ctx.dedented_code)
        if parse_error is not None or tree is None:
            _emit_parse_error_result(
                ctx,
                seq=step_ctx.seq,
                ns=ns,
                max_var_value_len=step_ctx.max_var_value_len,
                dedented_code=step_ctx.dedented_code,
                line_offset=step_ctx.line_offset,
                parse_error=parse_error,
                parse_error_line=parse_error_line,
            )
            return
        # Line numbers from here on are lines of the code that runs, so a
        # failure must quote that code: a block this parse had to canonicalize
        # is no longer line for line what was submitted.
        if canonical_code != step_ctx.dedented_code:
            step_ctx = replace(step_ctx, dedented_code=canonical_code)
        # A SyntaxWarning never refuses the block. It is reported in the Step's
        # text output ahead of anything the block prints.
        for parse_warning in parse_warnings:
            step_ctx.stderr_buf.write(
                parse_warning.render(line_offset=step_ctx.line_offset - 1) + "\n"
            )
        # Everything in the Step's text so far is the runtime's own report on
        # the source it was handed. The block's output starts here.
        step_ctx.stdout_buf.begin_block()
        # Only an Agent Step body is judged. A check script and a Code
        # Resource program reach this same flow through `exec_block`, and
        # neither is a Step body -- the host stated which one this is rather
        # than the sandbox inferring it from a synthesized identifier. A block
        # whose return may
        # not be taken is not refused: it runs, and the return fails the Step.
        # This is the half of the decision the tree can answer; whether the
        # Step produced output is answered by the finish factory at run time.
        return_refusals: Mapping[ast.Return, ReturnNotTaken] = (
            step_return_refusals(tree)
            if step_ctx.submission_kind is SandboxSubmissionKind.AGENT_STEP
            else {}
        )
    except SyntaxError:
        await _execute_with_compiled_exec(
            ctx=ctx,
            ns=ns,
            tool_maps=tool_maps,
            step_ctx=step_ctx,
        )
        return
    except BaseException as exc:
        await _handle_uncaught_exception(
            exc,
            ctx=ctx,
            ns=ns,
            tool_maps=tool_maps,
            step_ctx=step_ctx,
        )
        return

    await _execute_with_ast(
        tree,
        ctx=ctx,
        ns=ns,
        tool_maps=tool_maps,
        step_ctx=step_ctx,
        source_code=canonical_code,
        return_refusals=return_refusals,
    )


def emit_escaped_failure(
    ctx: SandboxProcessContext,
    *,
    seq: int,
    error: BaseException,
) -> None:
    """Send the Host a bare failure result for a failure the flow could not report.

    Everything the ordinary failure report reads (the exception text, the
    Step's ledgers, the workdir) may be what failed, so this message names only
    the exception's type and the wire fields the Host requires.
    """

    _write_msg(
        ctx,
        {
            "type": "exec_result",
            "seq": seq,
            "exit": "failure",
            "reason": (
                "The sandbox could not report this Step's failure: "
                f"{type(error).__name__}"
            ),
            "run_failure": False,
            "return_contract_refused": False,
            "validation_tool": None,
            "validation_signature": None,
            "failure_sentence": None,
            "failure_stated": False,
            "return_not_taken": None,
            "deadline_stop": False,
            "failed_code": "",
            "preceding_code": None,
            "failed_line": None,
            "tool_calls": [],
            "file_writes": [],
            "file_reads": [],
            "text_output": "",
        },
    )


async def exec_step_flow(
    msg: dict[str, object],
    ns: dict[str, object],
    ctx: SandboxProcessContext,
    tool_maps: ToolMaps,
) -> None:
    """Run one exec command; every failure that escapes still reaches the Host.

    The Host waits for this command's exec_result until the Step deadline, so a
    failure that ended the flow without one would read as a resource timeout.
    The ordinary reports run first; this is the last owner for what they could
    not report.
    """

    ctx.exec_result_sent = False
    original_events = (
        ns._kernel_ns.get("events") if isinstance(ns, _SandboxNS) else None
    )
    try:
        await _run_step_flow(msg, ns, ctx, tool_maps)
    except BaseException as exc:
        if _is_runtime_requested_cancellation(exc):
            raise
        logger.opt(exception=exc).error(
            "[sandbox.exec] step flow failed outside its failure report | "
            "run_id={} | type={}",
            ctx.run_id,
            type(exc).__name__,
        )
        if not ctx.exec_result_sent:
            raw_seq = msg.get("seq")
            emit_escaped_failure(
                ctx, seq=raw_seq if type(raw_seq) is int else 0, error=exc
            )
    finally:
        if ctx.patch.get("execution_mode") == "code":
            ctx.patch.pop("execution_mode")
            if isinstance(ns, _SandboxNS):
                ns.delete_kernel("args")
                ns.delete_kernel("NeedsDecision")
                ns.delete_kernel("handoff")
                ns.delete_kernel("task")
                if original_events is None:
                    ns.delete_kernel("events")
                else:
                    ns.update_kernel("events", original_events)
