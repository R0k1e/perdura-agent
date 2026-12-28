"""Run CodeRuns concurrently on the resident sandbox's one event loop.

The process runs one event loop for its lifetime and one shared namespace.
Each CodeRun is compiled against that namespace with top-level await and
started with ``create_task``. A context variable names the CodeRun's scope, so
its output, its syscalls and the tasks it creates belong to it. A CodeRun
settles once every task in its scope has finished, and cancelling one CodeRun
cancels only its own tasks.

A monitor thread records where each CodeRun is, so a Host that has to kill the
process can still say where every CodeRun stopped.
"""

from __future__ import annotations

import ast
import asyncio
import builtins
import contextvars
import errno
import faulthandler
import inspect
import io
import json
import linecache
import os
import re
import signal
import sys
import threading
import time
import traceback
import types
from collections.abc import Coroutine, Iterator, Mapping
from dataclasses import dataclass, field
from functools import partial
from hashlib import sha256
from operator import attrgetter
from pathlib import Path
from typing import IO, Any, Protocol, Unpack, runtime_checkable

import greenback
from loguru import logger
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.submitted_handle import (
    CURRENT_SUBMISSIONS,
    SubmittedHandle,
    submits_in,
)
from perdura.infra.runtime.sandbox.code_run_context import CodeRunContext, ContextHolder
from perdura.infra.runtime.sandbox.code_run_me import CodeRunMe, absent_tools
from perdura.infra.runtime.sandbox.code_run_protocol import (
    CODE_RUN_FILENAME_PREFIX,
    CODE_RUN_LOOP_FILE,
    CODE_RUN_OWN_END,
    CODE_RUN_POSITIONS_FILE,
    CODE_RUN_RESULT,
    CODE_RUN_STACKS_FILE,
    CODE_RUN_TASK_FAILURE,
    CodeRunTaskFailure,
)
from perdura.infra.runtime.sandbox.code_task_scope import (
    CodeTask,
    TaskFactory,
    TaskOptions,
    bind_submitted_handles,
)
from perdura.infra.runtime.sandbox.deadline_stop import (
    LineTrackingInjector,
    make_track_line,
)
from perdura.infra.runtime.sandbox.patches import code_run_file_check
from perdura.infra.runtime.sandbox.process_state import (
    CURRENT_SUBMISSION_SCOPE,
    SandboxProcessContext,
    SubmissionScope,
    file_size_limit,
)
from perdura.infra.runtime.sandbox.python_value import materialize_python_arguments
from perdura.infra.runtime.sandbox.syscall_bus import SandboxCtxBus, write_msg
from perdura.infra.runtime.sandbox.syscall_refusal import (
    explain_syscall_refusal,
    operation_at_raise_site,
    operation_named_in,
)
from perdura.infra.runtime.sandbox.workdir_traversal import (
    WorkdirSnapshot,
    walk_workdir,
    workdir_snapshot_delta,
)
from perdura.kernel.context.code_run_primitives import (
    CODE_LOOP_BLOCKED_SECONDS,
    OUTPUT_TAIL_CHARS,
    TRACEBACK_CHARS,
    CodeRunStopPoint,
    NeedsDecision,
)
from perdura.kernel.execution.namespace_generation import dump_namespace, load_namespace
from perdura.kernel.execution.namespace_state import (
    CodeRunContextBinding,
    CodeRuntimePreparation,
)
from perdura.kernel.execution.observation_render import (
    VALUE_EXCERPT_CHARS,
    build_result_text,
    build_value_excerpt,
)
from perdura.kernel.execution.public_value_projection import project_python_value
from perdura.kernel.execution.python_value import PythonValueGraph
from perdura.kernel.execution.workspace_changes import (
    WorkspaceChanges,
    build_workspace_changes,
)
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import StepId
from perdura.primitive.text import omission_line, whole_at

STACK_DUMP_SIGNAL = signal.SIGUSR2
_MONITOR_INTERVAL_SECONDS = 1.0
# How often the event loop marks that it still turns.
_LOOP_BEAT_SECONDS = 0.2
_COMPILE_FLAGS = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
_PACKAGE_ROOT = str(Path(__file__).resolve().parents[3])
_TASK_FAILURE = attrgetter("_log_traceback", "_exception")


def _unretrieved(task: asyncio.Task[object]) -> BaseException | None:
    """Read CPython's pending traceback without consuming it via Task.exception()."""

    pending, error = _TASK_FAILURE(task)
    return error if pending else None


def code_run_filename(token: str) -> str:
    """The filename a CodeRun's code compiles under, unique to that CodeRun."""

    return f"{CODE_RUN_FILENAME_PREFIX}{token}>"


# Captured at import, before the sandbox mediates `open`: the whole-output file
# is runtime bookkeeping the Host names, not a write of the CodeRun's code.
_REAL_OPEN = builtins.open
# Room the omission line takes at the head of a folded output tail.
_OMISSION_RESERVE_CHARS = 200


class _TailBuffer(io.TextIOBase):
    """Keep the last characters written to one output stream.

    With a spool, an output longer than the tail is also written whole to that
    file, and the tail opens with the omission line naming where it is.
    """

    def __init__(
        self,
        limit: int,
        *,
        spool_path: Path | None = None,
        spool_place: str = "",
    ) -> None:
        self._limit = limit
        self._digest = sha256()
        self._text = ""
        self._omitted = 0
        self._spool_path = spool_path
        self._spool_place = spool_place
        self._file: IO[str] | None = None

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        combined = self._text + text
        if self._spool_path is not None and len(combined) > self._limit:
            if self._file is None and self._omitted == 0:
                make_directories(self._spool_path.parent)
                self._file = _REAL_OPEN(self._spool_path, "w", encoding="utf-8")
                self._file.write(self._text)
            if self._file is not None:
                self._file.write(text)
        self._omitted += max(0, len(combined) - self._limit)
        self._digest.update(text.encode("utf-8", errors="surrogatepass"))
        self._text = combined[-self._limit :]
        return len(text)

    def digest(self) -> bytes:
        return self._digest.digest()

    @property
    def text(self) -> str:
        if self._file is None:
            return self._text
        self._file.flush()
        kept = self._text[-(self._limit - _OMISSION_RESERVE_CHARS) :]
        omitted = self._omitted + len(self._text) - len(kept)
        return f"{omission_line(omitted, whole_at(self._spool_place))}\n{kept}"

    def release(self) -> None:
        """Close the whole-output file once the CodeRun reported its output."""

        if self._file is not None:
            self._file.close()


def _stdout_buffer(context: CodeRunContextBinding) -> _TailBuffer:
    """The stdout of one CodeRun, folded whole to its file under me.agentdir."""

    if context.code_run_id is None:
        return _TailBuffer(OUTPUT_TAIL_CHARS)
    relative = f"stdout/{context.code_run_id}.txt"
    return _TailBuffer(
        OUTPUT_TAIL_CHARS,
        spool_path=context.agentdir / relative,
        spool_place=f"me.agentdir / '{relative}'",
    )


@dataclass
class CodeRunTask(ContextHolder):
    """The live state of one CodeRun inside the sandbox."""

    token: str
    filename: str
    source_lines: list[str]
    args: Mapping[str, object]
    started_at: float = field(default_factory=time.time)
    stdout: _TailBuffer = field(default_factory=lambda: _TailBuffer(OUTPUT_TAIL_CHARS))
    stderr: _TailBuffer = field(default_factory=lambda: _TailBuffer(OUTPUT_TAIL_CHARS))
    tasks: set[asyncio.Task[object]] = field(default_factory=set)
    task_ended: asyncio.Event = field(default_factory=asyncio.Event)
    failed_tasks: list[asyncio.Task[object]] = field(default_factory=list)
    unwatched: list[asyncio.Task[object]] = field(default_factory=list)
    # Those of the calls it submitted; the others are its own.
    submitting: set[asyncio.Task[object]] = field(default_factory=set)
    main: asyncio.Task[None] | None = None
    cancel_requested: bool = False
    submissions: list[SubmittedHandle] = field(default_factory=list)
    # This CodeRun's own copy of me.context, read on first use.
    context: CodeRunContext | None = None
    # The MCP servers it connects before its code, by the Handle name.
    connect_mcp: Mapping[str, str] = field(default_factory=dict)

    def printed_sha256(self) -> str:
        return sha256(self.stdout.digest() + self.stderr.digest()).hexdigest()

    def release_task(self, task: asyncio.Task[object]) -> None:
        self.tasks.discard(task)
        self.submitting.discard(task)
        self.task_ended.set()

    def line_text(self, line: int) -> str | None:
        if 1 <= line <= len(self.source_lines):
            return self.source_lines[line - 1].rstrip()
        return None


def current_code_run() -> CodeRunTask | None:
    scope = CURRENT_SUBMISSION_SCOPE.get()
    run = None if scope is None else scope.code_run
    return run if isinstance(run, CodeRunTask) else None


class _ScopedStream(io.TextIOBase):
    """``sys.stdout`` or ``sys.stderr``: the running CodeRun's, else the process's."""

    def __init__(self, fallback: IO[str], *, stderr: bool) -> None:
        self._fallback = fallback
        self._stderr = stderr

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        run = current_code_run()
        if run is None:
            return self._fallback.write(text)
        return (run.stderr if self._stderr else run.stdout).write(text)

    def flush(self) -> None:
        if current_code_run() is None:
            self._fallback.flush()


class ScopedArguments(Mapping[str, object]):
    """``args``: the arguments of whichever CodeRun reads it."""

    def _current(self) -> Mapping[str, object]:
        run = current_code_run()
        return {} if run is None else run.args

    def __getitem__(self, key: str) -> object:
        return self._current()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._current())

    def __len__(self) -> int:
        return len(self._current())

    def __repr__(self) -> str:
        return repr(dict(self._current()))


@dataclass
class CodeRunHost:
    """The process-wide owner of every running CodeRun."""

    ctx: SandboxProcessContext
    runs: dict[str, CodeRunTask] = field(default_factory=dict)
    installed: bool = False
    monitor: threading.Thread | None = None
    stop_monitor: threading.Event = field(default_factory=threading.Event)
    stacks: IO[str] | None = None
    me: CodeRunMe | None = None
    # When the event loop last turned, and the thread it turns on.
    loop_beat: float = field(default_factory=time.monotonic)
    loop_thread: int | None = None

    def install(
        self,
        ns: dict[str, Any],
        loop: asyncio.AbstractEventLoop,
        context: CodeRunContextBinding,
    ) -> None:
        """Make the process ready to run CodeRuns; ``me`` takes each start's binding."""

        if self.me is not None:
            self.me.bind(context)
        if self.installed:
            return
        self.me = CodeRunMe(context)
        previous = loop.get_task_factory()
        if previous is not None and not isinstance(previous, TaskFactory):
            raise TypeError("The previous asyncio task factory is not callable")

        def create_task(
            event_loop: asyncio.AbstractEventLoop,
            coroutine: Coroutine[object, object, object],
            **kwargs: Unpack[TaskOptions],
        ) -> asyncio.Future[object]:
            context = kwargs.get("context")
            scope = (
                CURRENT_SUBMISSION_SCOPE.get()
                if context is None
                else context.get(CURRENT_SUBMISSION_SCOPE)
            )
            run = None if scope is None else scope.code_run
            submitting = submits_in(context)
            if isinstance(run, CodeRunTask) and not submitting:
                child = CodeTask(coroutine, loop=event_loop, **kwargs)
                greenback.bestow_portal(child)
                run.tasks.add(child)
                asyncio.Task.add_done_callback(child, partial(self._task_ended, run))
                return child
            task: asyncio.Future[object] = (
                asyncio.Task(coroutine, loop=event_loop, **kwargs)
                if previous is None
                else previous(event_loop, coroutine, **kwargs)
            )
            if isinstance(run, CodeRunTask) and isinstance(task, asyncio.Task):
                # So that me.get, me.context and open() ask the Host from here too.
                greenback.bestow_portal(task)
                run.tasks.add(task)
                task.add_done_callback(run.release_task)
                if submitting:
                    run.submitting.add(task)
            return task

        loop.set_task_factory(create_task)
        sys.stdout = _ScopedStream(sys.stdout, stderr=False)
        sys.stderr = _ScopedStream(sys.stderr, stderr=True)
        update = getattr(ns, "update_kernel", None)
        bindings: dict[str, object] = {
            "args": ScopedArguments(),
            "NeedsDecision": NeedsDecision,
            "me": self.me,
            "__track_line__": make_track_line(self.ctx),
        }
        docs = SandboxCtxBus(self.ctx).tool_docs_snapshot
        if docs is not None:
            bindings.update(absent_tools(docs.absent_names, ns))
        for name, value in bindings.items():
            if callable(update):
                update(name, value)
            else:
                ns[name] = value
        artifacts = Path(self.ctx.runtime_artifacts_root)
        self.stacks = (artifacts / CODE_RUN_STACKS_FILE).open("w", encoding="utf-8")
        faulthandler.register(STACK_DUMP_SIGNAL, file=self.stacks, all_threads=True)
        self._beat(loop)
        self.monitor = threading.Thread(
            target=self._record_positions,
            args=(artifacts / CODE_RUN_POSITIONS_FILE, artifacts / CODE_RUN_LOOP_FILE),
            name="perdura-code-run-monitor",
            daemon=True,
        )
        self.monitor.start()
        self.installed = True

    def _task_ended(self, run: CodeRunTask, task: CodeTask) -> None:
        run.release_task(task)
        if task is run.main or _unretrieved(task) is None:
            return
        run.failed_tasks.append(task)
        if not task.waited_for:
            if not run.unwatched:
                task.get_loop().call_soon(self._tell_task_failures, run)
            run.unwatched.append(task)

    def _tell_task_failures(self, run: CodeRunTask) -> None:
        batch, run.unwatched = run.unwatched, []
        if self.runs.get(run.token) is not run or run.cancel_requested:
            return
        errors = [error for task in batch if (error := _unretrieved(task)) is not None]
        if not errors:
            return
        rendered, line = _agent_traceback(errors[0], run)
        lines = {
            number
            for error in errors[1:]
            if (number := _failure_line(error, run)) is not None
        }
        lines.discard(line)
        failure = CodeRunTaskFailure(
            stopped_at=CodeRunStopPoint(
                line=line, text=None if line is None else run.line_text(line)
            ),
            detail=rendered,
            count=len(errors),
            other_lines=tuple(sorted(lines)),
        )
        write_msg(
            self.ctx,
            {
                "type": CODE_RUN_TASK_FAILURE,
                "submission_token": run.token,
                "failure": failure.model_dump(mode="json"),
            },
        )

    def _beat(self, loop: asyncio.AbstractEventLoop) -> None:
        """Mark that the event loop turned; runs on the loop itself."""

        self.loop_beat = time.monotonic()
        self.loop_thread = threading.get_ident()
        loop.call_later(_LOOP_BEAT_SECONDS, self._beat, loop)

    def _loop_block(self) -> dict[str, object]:
        """The CodeRun whose synchronous code holds the loop past the threshold.

        Read from the monitor thread: the loop thread's frames are where it is
        stuck, and the innermost frame of a CodeRun's own code names the line.
        """

        blocked = time.monotonic() - self.loop_beat
        if blocked < CODE_LOOP_BLOCKED_SECONDS or self.loop_thread is None:
            return {}
        frame = sys._current_frames().get(self.loop_thread)
        by_filename = {run.filename: run for run in tuple(self.runs.values())}
        while frame is not None:
            run = by_filename.get(frame.f_code.co_filename)
            if run is not None:
                line = frame.f_lineno
                return {
                    "token": run.token,
                    "blocked_seconds": round(blocked, 1),
                    "line": line if line and line > 0 else None,
                    "text": run.line_text(line or 0),
                }
            frame = frame.f_back
        return {}

    def _record_positions(self, path: Path, loop_path: Path) -> None:
        while not self.stop_monitor.wait(_MONITOR_INTERVAL_SECONDS):
            try:
                temporary = loop_path.with_suffix(".tmp")
                temporary.write_text(json.dumps(self._loop_block()), encoding="utf-8")
                os.replace(temporary, loop_path)
            except Exception as error:
                logger.warning("CodeRun event-loop record failed: {}", error)
            try:
                positions = {}
                for run in tuple(self.runs.values()):
                    scope = _scope_of(run)
                    line = 0 if scope is None else scope.current_line
                    positions[run.token] = {
                        "line": line if line > 0 else None,
                        "text": run.line_text(line),
                        "waiting_for": None if scope is None else scope.waiting_for,
                    }
                temporary = path.with_suffix(".tmp")
                temporary.write_text(json.dumps(positions), encoding="utf-8")
                os.replace(temporary, path)
            except Exception as error:
                logger.warning("CodeRun position record failed: {}", error)


_SCOPES: dict[str, SubmissionScope] = {}


def _scope_of(run: CodeRunTask) -> SubmissionScope | None:
    return _SCOPES.get(run.token)


def last_code_to_run() -> SubmissionScope | None:
    """The scope of the running CodeRun whose code ran most recently, if any."""

    running = [scope for scope in tuple(_SCOPES.values()) if scope.in_agent_exec]
    return max(running, key=lambda scope: scope.last_turn) if running else None


def _code_run_host(ctx: SandboxProcessContext) -> CodeRunHost:
    host = getattr(ctx, "code_run_host", None)
    if not isinstance(host, CodeRunHost):
        host = CodeRunHost(ctx)
        ctx.code_run_host = host
    return host


def _decode_start(
    ctx: SandboxProcessContext, encoded: bytes
) -> tuple[dict[str, object], CodeRunContextBinding]:
    """One CodeRun's arguments and the Context binding sent with its start."""

    decoded = load_namespace(encoded)
    if not isinstance(decoded, dict):
        raise TypeError("A CodeRun start must arrive as a namespace")
    preparation = decoded.get("preparation")
    if not isinstance(preparation, CodeRuntimePreparation):
        raise TypeError("CodeRun arguments require a CodeRuntimePreparation")
    context = decoded.get("context")
    if not isinstance(context, CodeRunContextBinding):
        raise TypeError("A CodeRun start requires its Context binding")
    if context.context_id != ctx.context_id:
        raise ValueError("A CodeRun's Context binding belongs to another Context")
    return materialize_python_arguments(preparation.args), context


def start_code_run(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
    ns: dict[str, Any],
    loop: asyncio.AbstractEventLoop,
) -> None:
    """Start one CodeRun as its own task beside any already running."""

    host = _code_run_host(ctx)
    token = str(msg["submission_token"])
    if token in host.runs:
        raise RuntimeError(f"CodeRun is already running: {token!r}")
    (encoded,) = msg["attachments"]
    args, context = _decode_start(ctx, encoded)
    host.install(ns, loop, context)
    ctx.extend_grounded_write_grants(context.grounded_write_grants)
    code = str(msg["code"])
    filename = code_run_filename(token)
    run = CodeRunTask(
        token=token,
        filename=filename,
        source_lines=code.splitlines(keepends=True),
        args=args,
        connect_mcp=context.connect_mcp,
        stdout=_stdout_buffer(context),
    )
    linecache.cache[filename] = (len(code), None, run.source_lines, filename)
    scope = SubmissionScope()
    scope.code_run = run
    scope.code_run_id = context.code_run_id
    scope.current_step_id = StepId(token)
    if (file_limit := msg.get("file_limit")) is not None:
        scope.file_limit = code_run_file_check(ctx.patch, file_limit)
    raw_trace = msg.get("trace_context")
    scope.trace_context = raw_trace if isinstance(raw_trace, str) else None
    context = contextvars.copy_context()
    context.run(CURRENT_SUBMISSION_SCOPE.set, scope)
    context.run(CURRENT_SUBMISSIONS.set, run.submissions)
    host.runs[token] = run
    _SCOPES[token] = scope
    run.main = loop.create_task(
        greenback.with_portal_run(_run, host, run, code, ns),
        name=f"code-run:{token}",
        context=context,
    )
    run.main.add_done_callback(lambda task: _report_unstarted(host, run, task))


def _report_unstarted(host: CodeRunHost, run: CodeRunTask, task: asyncio.Task) -> None:
    """Settle a CodeRun whose task ended before its flow could report it.

    The flow unregisters its CodeRun before it reports; one still registered
    never reached the flow, and nothing else would settle it.
    """

    if host.runs.get(run.token) is not run:
        return
    host.runs.pop(run.token, None)
    _SCOPES.pop(run.token, None)
    cancelled = task.cancelled()
    error = None if cancelled else task.exception()
    run.stdout.release()
    write_msg(
        host.ctx,
        {
            "type": CODE_RUN_RESULT,
            "submission_token": run.token,
            "exit": "cancelled" if cancelled and run.cancel_requested else "failed",
            "exception_type": None if error is None else type(error).__name__,
            "detail": "The CodeRun was cancelled"
            if cancelled and run.cancel_requested
            else f"The CodeRun could not start: {error or 'it was stopped'}",
            "traceback": None,
            "failed_line": None,
            "decision": None,
            "value_excerpt": None,
            "value_projection": None,
            "file_writes": [],
            "stdout_tail": "",
            "stderr_tail": "",
            "printed_sha256": run.printed_sha256(),
        },
    )


def cancel_code_run(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
    _ns: dict[str, Any],
    _loop: asyncio.AbstractEventLoop,
) -> None:
    """Raise CancelledError in one CodeRun's tasks only."""

    run = _code_run_host(ctx).runs.get(str(msg.get("submission_token")))
    if run is None:
        return
    run.cancel_requested = True
    if run.main is not None:
        run.main.cancel()
    for task in tuple(run.tasks):
        task.cancel()


def _split_value_expression(
    tree: ast.Module,
) -> tuple[ast.Module, ast.Expression | None]:
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        last = tree.body[-1]
        if not isinstance(last, ast.Expr):
            raise TypeError("Expected an expression statement")
        expression = ast.Expression(body=last.value)
        ast.copy_location(expression, last)
        return ast.Module(body=tree.body[:-1], type_ignores=[]), expression
    return tree, None


async def _evaluate(compiled: types.CodeType, ns: dict[str, Any]) -> object:
    evaluator = builtins.__dict__["eval"]
    result = evaluator(compiled, ns)
    if compiled.co_flags & inspect.CO_COROUTINE:
        scope = CURRENT_SUBMISSION_SCOPE.get()
        if scope is not None:
            scope.code_coroutine = result
        return await result
    return result


def _failure_line(error: BaseException, run: CodeRunTask) -> int | None:
    line = None
    for frame, number in traceback.walk_tb(error.__traceback__):
        if frame.f_code.co_filename == run.filename:
            line = number
    return line


def _agent_traceback(error: BaseException, run: CodeRunTask) -> tuple[str, int | None]:
    """The traceback without the runtime's own frames, and the CodeRun's line."""

    frames = [
        frame
        for frame in traceback.extract_tb(error.__traceback__)
        if frame.filename == run.filename
        or not frame.filename.startswith(_PACKAGE_ROOT)
    ]
    line = _failure_line(error, run)
    rendered = "".join(
        [
            "Traceback (most recent call last):\n",
            *traceback.format_list(frames),
            *traceback.format_exception_only(type(error), error),
        ]
    )
    if len(rendered) > TRACEBACK_CHARS:
        rendered = rendered[-TRACEBACK_CHARS:]
    return rendered, line


async def _await_scope(host: CodeRunHost, run: CodeRunTask) -> None:
    """Structured settlement: wait until every task the CodeRun started ends.

    The Host learns when only submitted calls are left: one that waits for a
    person then stays open without this code, and the others finish first.
    """

    current = asyncio.current_task()
    told = False
    while pending := tuple(task for task in run.tasks if task is not current):
        if run.cancel_requested:
            for task in pending:
                task.cancel()
        own = tuple(task for task in pending if task not in run.submitting)
        if not own and not told:
            told = True
            write_msg(
                host.ctx, {"type": CODE_RUN_OWN_END, "submission_token": run.token}
            )
        await run.task_ended.wait()
        run.task_ended.clear()


def _unobserved_failure(run: CodeRunTask) -> BaseException | None:
    """Take the first failure the code left unread at settlement."""

    for task in run.failed_tasks:
        if _unretrieved(task) is not None:
            return task.exception()
    return next(
        (
            failure
            for submitted in run.submissions
            if (failure := submitted.unobserved_failure()) is not None
        ),
        None,
    )


def _record_failure(
    run: CodeRunTask,
    error: BaseException,
    report: dict[str, Any],
    ns: Mapping[str, object],
) -> None:
    rendered, line = _agent_traceback(error, run)
    report["exit"] = "failed"
    report["traceback"] = rendered
    report["exception_type"] = type(error).__name__
    report["detail"] = failure_detail(error, run.filename, ns)
    report["failed_line"] = line


@runtime_checkable
class _RuntimeNames(Protocol):
    def hidden_runtime_names(self) -> dict[str, object]: ...


@runtime_checkable
class _KernelNameQuery(Protocol):
    def binds_kernel_name(self, name: str) -> bool: ...


_NAME_ERROR_PATTERN = re.compile(
    r"^(?:name '([A-Za-z_]\w*)' is not defined"
    r"|cannot access (?:local|free) variable '([A-Za-z_]\w*)')"
)


def _failing_code_run_line(error: BaseException, filename: str) -> str:
    """The innermost source line of the CodeRun that raised `error`, if any."""

    for frame in reversed(traceback.extract_tb(error.__traceback__)):
        if frame.filename == filename or frame.filename.startswith(
            CODE_RUN_FILENAME_PREFIX
        ):
            if frame.line:
                return frame.line
            if frame.lineno is not None:
                return linecache.getline(frame.filename, frame.lineno).strip()
    return ""


def _syscall_refusal_remedy(error: BaseException, line: str) -> str | None:
    """Name the unadmitted syscall when code fails with EPERM on a mapped call."""

    if not isinstance(error, OSError) or error.errno != errno.EPERM:
        return None
    operation = operation_at_raise_site(error) or operation_named_in(line)
    if operation is None:
        return None
    return explain_syscall_refusal(operation)


def _runtime_module_remedy(
    error: BaseException, ns: Mapping[str, object]
) -> str | None:
    """Tell code that a runtime-provided module or name needs no import."""

    if not isinstance(ns, _KernelNameQuery):
        return None
    candidate: str | None = None
    if isinstance(error, ImportError):
        raw_name = error.name
        if isinstance(raw_name, str) and raw_name:
            candidate = raw_name.split(".", 1)[0]
    elif isinstance(error, NameError):
        raw_name = getattr(error, "name", None)
        if isinstance(raw_name, str) and raw_name:
            candidate = raw_name
        else:
            match = _NAME_ERROR_PATTERN.match(str(error))
            if match is not None:
                candidate = match.group(1) or match.group(2)
    if candidate is None or not ns.binds_kernel_name(candidate):
        return None
    return (
        f"{candidate} is already provided by the runtime; "
        f"use {candidate} directly without import."
    )


def _hidden_name_remedy(
    error: BaseException, line: str, ns: Mapping[str, object]
) -> str | None:
    """How to get back a runtime name that a variable of the Agent hides.

    A hidden runtime name shows itself as an attribute missing on the variable,
    or as a type error on a line of the Agent's code that uses it.
    """

    if not isinstance(error, AttributeError | TypeError) or not isinstance(
        ns, _RuntimeNames
    ):
        return None
    used = [
        name
        for name, value in ns.hidden_runtime_names().items()
        if re.search(rf"(?<![\w.]){re.escape(name)}(?!\w)", line)
        and (not isinstance(error, AttributeError) or value is error.obj)
    ]
    return (
        " ".join(
            f"{name} is a variable of yours that hides the runtime {name}: "
            f"run `del {name}` to use the runtime {name} again, or give your "
            "variable a different name."
            for name in used
        )
        or None
    )


def failure_detail(
    error: BaseException, filename: str, ns: Mapping[str, object]
) -> str:
    """What a failed CodeRun settles with: its error, and its remedy when known."""

    detail = traceback.format_exception_only(type(error), error)[-1].strip()
    if (
        isinstance(error, SyntaxError)
        and error.filename == filename
        and error.msg == "'return' outside function"
    ):
        return (
            f"{detail}. There is no top-level return: leave the value as the "
            "last expression."
        )
    line = _failing_code_run_line(error, filename)
    remedies = tuple(
        item
        for item in (
            _syscall_refusal_remedy(error, line),
            _runtime_module_remedy(error, ns),
            _hidden_name_remedy(error, line, ns),
        )
        if item is not None
    )
    if not remedies:
        return detail
    return "\n".join((detail, *remedies))


def _encode_value(value: object) -> bytes:
    """A value as its Host stores it, within the largest object code may make."""

    encoded = (
        value.payload if isinstance(value, PythonValueGraph) else dump_namespace(value)
    )
    limit = file_size_limit()
    if limit is not None and len(encoded) > limit:
        raise ValueError(f"{len(encoded)} bytes exceed the limit of {limit} bytes")
    return encoded


async def walk_workdir_to_its_end(root: str) -> WorkdirSnapshot:
    """Finish the closing walk even if a late cancellation reaches this task."""

    walk_task: asyncio.Task[WorkdirSnapshot] = asyncio.create_task(
        asyncio.to_thread(walk_workdir, root)
    )
    while True:
        try:
            return await asyncio.shield(walk_task)
        except asyncio.CancelledError:
            # A loop that closes cancels the walk itself; that ends the wait.
            if walk_task.cancelled():
                raise


async def _run(
    host: CodeRunHost,
    run: CodeRunTask,
    code: str,
    ns: dict[str, Any],
) -> None:
    ctx = host.ctx
    report: dict[str, Any] = {
        "type": CODE_RUN_RESULT,
        "submission_token": run.token,
        "value_excerpt": None,
        "value_projection": None,
        "traceback": None,
        "exception_type": None,
        "detail": "",
        "failed_line": None,
        "decision": None,
    }
    ctx.begin_step_file_ledger()
    workdir_root = os.path.realpath(ctx.workdir) if ctx.workdir else ""
    workdir_before: WorkdirSnapshot | None = None
    try:
        try:
            workdir_before = await asyncio.to_thread(walk_workdir, workdir_root)
            ctx.in_agent_exec = True
            # The configured MCP servers connect as calls of this CodeRun. One
            # that does not is named in the output; the code can try again.
            for public_name, server in run.connect_mcp.items():
                if dict.__contains__(ns, public_name):
                    continue
                try:
                    ns[public_name] = await ns["mcp"].connect(server)
                except Exception as error:
                    print(
                        f"The MCP server {server!r} did not connect ahead "
                        f"({type(error).__name__}: {error}); "
                        f"`await mcp.connect({server!r})` tries it again."
                    )
            tree = ast.parse(code, filename=run.filename)
            body, expression = _split_value_expression(tree)
            body = LineTrackingInjector().visit(body)
            ast.fix_missing_locations(body)
            await _evaluate(
                compile(body, run.filename, "exec", flags=_COMPILE_FLAGS), ns
            )
            value: object = None
            if expression is not None:
                ctx.current_line = expression.body.lineno
                value = await _evaluate(
                    compile(expression, run.filename, "eval", flags=_COMPILE_FLAGS),
                    ns,
                )
                if isinstance(value, ScopedArguments):
                    # `args` names this CodeRun's own arguments, which the
                    # value is: a maintenance pass returns its edited `args`.
                    value = run.args
            await _await_scope(host, run)
        except NeedsDecision as decision:
            await _await_scope(host, run)
            report["exit"] = "needs_decision"
            report["decision"] = decision.request.model_dump(mode="json")
            report["detail"] = decision.request.reason
        except asyncio.CancelledError as error:
            await _await_scope(host, run)
            if not run.cancel_requested:
                _record_failure(run, error, report, ns)
            else:
                report["exit"] = "cancelled"
                report["detail"] = "The CodeRun was cancelled"
        except KeyboardInterrupt:
            raise
        except BaseException as error:
            # SystemExit raised by Agent code fails its own CodeRun; the
            # process and its namespace stay for the next one.
            await _await_scope(host, run)
            _record_failure(run, error, report, ns)
        else:
            if (failure := _unobserved_failure(run)) is not None:
                _record_failure(run, failure, report, ns)
            else:
                report["exit"] = "succeeded"
                if value is not None:
                    report["value_excerpt"] = build_result_text(value)
                    report["value_projection"] = project_python_value(
                        value,
                        fallback_excerpt=build_value_excerpt(
                            value, VALUE_EXCERPT_CHARS
                        ),
                    ).model_dump(mode="json")
                    if not isinstance(value, BaseHandle):
                        try:
                            report["attachments"] = [_encode_value(value)]
                        except Exception as error:
                            logger.debug("CodeRun value is not durable: {}", error)
    finally:
        scope = CURRENT_SUBMISSION_SCOPE.get()
        report["namespace_reads"] = sorted(scope.namespace_reads) if scope else []
        ctx.in_agent_exec = False
        host.runs.pop(run.token, None)
        _SCOPES.pop(run.token, None)
    try:
        bind_submitted_handles(ns)
        report["file_writes"] = ctx.resolved_step_file_writes()
        report["file_reads"] = ctx.resolved_step_file_reads()
        if workdir_before is not None:
            workdir_after = await walk_workdir_to_its_end(workdir_root)
            workdir_delta = workdir_snapshot_delta(
                root=workdir_root,
                previous=workdir_before,
                current=workdir_after,
            )
            changes = build_workspace_changes(
                ctx.all_resolved_step_file_writes(), workdir_delta
            )
            report["workspace_changes"] = (
                None if changes is None else changes.model_dump(mode="json")
            )
        reads = ctx.take_source_reads()
        report["source_reads"] = (
            None if reads is None else reads.model_dump(mode="json")
        )
    except Exception as error:
        logger.opt(exception=error).warning("CodeRun closing bookkeeping failed")
        # What changed is unknown now, and not nothing.
        report["workspace_changes"] = WorkspaceChanges(incomplete=True).model_dump(
            mode="json"
        )
    if run.context is not None:
        try:
            report["context_edit"] = run.context.edit()
        except Exception as error:
            logger.opt(exception=error).warning("me.context edit was unreadable")
            report["context_edit"] = {"invalid": True}
    report["stdout_tail"] = run.stdout.text
    run.stdout.release()
    report["stderr_tail"] = run.stderr.text
    report["printed_sha256"] = run.printed_sha256()
    ctx.last_settled_code_run = StepId(run.token)
    write_msg(ctx, report)


__all__ = [
    "STACK_DUMP_SIGNAL",
    "CodeRunHost",
    "ScopedArguments",
    "cancel_code_run",
    "code_run_filename",
    "start_code_run",
    "walk_workdir_to_its_end",
]
