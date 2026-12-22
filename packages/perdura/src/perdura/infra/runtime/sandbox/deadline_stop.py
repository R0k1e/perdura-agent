"""Track source statements and raise a block's compute deadline into its code.

The block's code runs on the main thread, on the loop that also reads the
Host's commands, so nothing outside the process can reach code that does not
yield. A real-time interval timer armed for the block's own deadline can: its
handler runs on the main thread at the instruction that thread was executing.

The handler raises only where the nearest frame that is not library code is
the Agent's. Anywhere else the stop is pending, and the runtime delivers it at
its own safe points: the line marker that precedes every statement of a block
body, and every call to the Host that is in flight.
"""

from __future__ import annotations

import ast
import asyncio
import signal
import threading
import time
import types
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import TypeGuard

import perdura
from perdura.abi.execution.sandbox import StepDeadlineExceeded
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext

# The file name every block of Agent code is compiled under.
AGENT_CODE_FILENAME = "<agent>"
# How often the stop is raised again in code that caught it and kept running.
STOP_TICK_SECONDS = 0.05

_RUNTIME_SOURCE_ROOTS = tuple(
    str(Path(entry).resolve()) + "/" for entry in perdura.__path__
)


class FrameOwner(StrEnum):
    AGENT = "agent"
    RUNTIME = "runtime"
    NOBODY = "nobody"


def nearest_frame_owner(
    frame: types.FrameType | None,
    *,
    ignored_filenames: tuple[str, ...] = (),
    agent_filename_prefix: str | tuple[str, ...] = AGENT_CODE_FILENAME,
) -> FrameOwner:
    """Who owns the nearest frame, outward from *frame*, that is not library code."""

    current = frame
    while current is not None:
        filename = current.f_code.co_filename
        if filename in ignored_filenames:
            current = current.f_back
            continue
        if filename.startswith(agent_filename_prefix):
            return FrameOwner.AGENT
        if filename.startswith(_RUNTIME_SOURCE_ROOTS):
            return FrameOwner.RUNTIME
        current = current.f_back
    return FrameOwner.NOBODY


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


class LineTrackingInjector(ast.NodeTransformer):
    """Inject __track_line__(lineno) before each statement of the submitted code.

    The marker is what attributes a tool call and an output chunk to the line
    that produced it, so it follows the statements rather than the module's top
    level: a call written inside a `with`, `for`, `if` or `try` body belongs to
    that call's own line, not to the line the enclosing block opens on.

    Descent stops at any nested function or class. Their bodies run under
    whichever execution calls them, while their line numbers belong to the one
    that compiled them, so a marker inside one would report a line of another
    execution's source. A call an Agent-defined helper issues therefore keeps
    the line of the statement that called the helper.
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


def raise_pending_deadline_stop(ctx: SandboxProcessContext) -> None:
    """Deliver a pending stop at a statement boundary of the block's body."""

    if ctx.deadline_stop_armed and ctx.deadline_stop_pending:
        ctx.deadline_stop_pending = False
        raise StepDeadlineExceeded()


def make_track_line(ctx: SandboxProcessContext) -> Callable[[int], None]:
    """Build the __track_line__ callable injected into the sandbox namespace.

    Each call updates ctx.current_line so the output buffer can record which
    source line produced each output chunk.
    """

    def __track_line__(lineno: int) -> None:
        ctx.current_line = lineno
        raise_pending_deadline_stop(ctx)

    return __track_line__


def _fail_calls_in_flight(ctx: SandboxProcessContext) -> None:
    """Raise the stop at every ``await`` of a call the Host has not answered."""

    if not ctx.deadline_stop_armed:
        return
    for pending in tuple(ctx.pending_syscalls.values()):
        if not pending.done():
            pending.set_exception(StepDeadlineExceeded())


def _timer_is_available() -> bool:
    return (
        hasattr(signal, "setitimer")
        and threading.current_thread() is threading.main_thread()
    )


@contextmanager
def armed_deadline_stop(ctx: SandboxProcessContext) -> Iterator[None]:
    """Stop the code run inside this scope when the block's deadline is reached."""

    deadline_at = ctx.current_deadline_at
    if deadline_at is None or not _timer_is_available():
        yield
        return
    loop = asyncio.get_running_loop()

    def _on_tick(signum: int, frame: types.FrameType | None) -> None:
        del signum
        if not ctx.deadline_stop_armed:
            return
        if nearest_frame_owner(frame) is FrameOwner.AGENT:
            ctx.deadline_stop_pending = False
            raise StepDeadlineExceeded()
        ctx.deadline_stop_pending = True
        loop.call_soon_threadsafe(_fail_calls_in_flight, ctx)

    previous_handler = signal.signal(signal.SIGALRM, _on_tick)
    ctx.deadline_stop_pending = False
    ctx.deadline_stop_armed = True
    armed_at = time.monotonic()
    previous_timer = signal.setitimer(
        signal.ITIMER_REAL,
        max(deadline_at - time.time(), STOP_TICK_SECONDS),
        STOP_TICK_SECONDS,
    )
    try:
        yield
    finally:
        # Cleared first: a tick between here and the disarm does nothing.
        ctx.deadline_stop_armed = False
        ctx.deadline_stop_pending = False
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        previous_remaining, previous_interval = previous_timer
        if previous_remaining > 0:
            previous_remaining = max(
                previous_remaining - (time.monotonic() - armed_at), 1e-6
            )
        signal.setitimer(signal.ITIMER_REAL, previous_remaining, previous_interval)


__all__ = [
    "AGENT_CODE_FILENAME",
    "STOP_TICK_SECONDS",
    "FrameOwner",
    "armed_deadline_stop",
    "nearest_frame_owner",
    "raise_pending_deadline_stop",
]
