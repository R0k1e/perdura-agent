"""Cheap in-memory Host startup phase clock and one-shot span emitter.

One epoch origin anchors monotonic elapsed time for every phase and CLI cut.
Each phase duration is written to the Host log once startup completes, and
spans go to the process tracer ``open_trace_capture`` installed, if any.
Diagnostics read the in-memory snapshot.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import monotonic_ns, time_ns

from loguru import logger
from opentelemetry import trace
from perdura.abi.observability import (
    RuntimeStartupPhaseName,
    RuntimeStartupPhaseView,
    RuntimeStartupView,
)
from perdura.infra.telemetry.otel import get_tracer

_HOST_STARTUP_SPAN = "host.startup"
_CLI_RUN_SPAN = "cli.run"
_PHASE_SPAN: dict[RuntimeStartupPhaseName, str] = {
    RuntimeStartupPhaseName.CONFIG_LOAD: "host.startup.config_load",
    RuntimeStartupPhaseName.PLUGIN_DECLARATION: "host.startup.plugin_declaration",
    RuntimeStartupPhaseName.BROWSER_PROBE: "host.startup.browser_probe",
    RuntimeStartupPhaseName.PROCESS_BOUNDARY: "host.startup.process_boundary",
    RuntimeStartupPhaseName.STORE_OPEN: "host.startup.store_open",
    RuntimeStartupPhaseName.STORE_RECOVER: "host.startup.store_recover",
    RuntimeStartupPhaseName.PROVIDER_INIT: "host.startup.provider_init",
    RuntimeStartupPhaseName.HTTP_READY: "host.startup.http_ready",
}

_ACTIVE: ContextVar[StartupTrace | None] = ContextVar("startup_trace", default=None)


class _OpenCut:
    """One named interval that stops at first yield or on the contiguous exit."""

    def __init__(self, owner: StartupTrace, name: RuntimeStartupPhaseName) -> None:
        self._owner = owner
        self._name = name
        self._start_ns = owner.timestamp_ns()
        self._stopped = False

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._owner.record(self._name, self._start_ns, self._owner.timestamp_ns())


class StartupTrace:
    """One Host lifetime's startup intervals, plus an optional CLI-run mark."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._epoch_origin_ns = time_ns()
        self._monotonic_origin_ns = monotonic_ns()
        self._phases: list[RuntimeStartupPhaseView] = []
        self._started: set[RuntimeStartupPhaseName] = set()
        self._host_emitted = False
        self._cli_run_start_ns: int | None = None
        self._cli_run_end_ns: int | None = None

    def timestamp_ns(self) -> int:
        """Project elapsed time onto this startup record's fixed epoch origin."""
        return self._epoch_origin_ns + monotonic_ns() - self._monotonic_origin_ns

    def start(self, name: RuntimeStartupPhaseName) -> _OpenCut:
        with self._lock:
            if name in self._started:
                raise ValueError(
                    f"StartupTrace.start: phase already started; phase={name.value}"
                )
            self._started.add(name)
        return _OpenCut(self, name)

    @contextmanager
    def phase(self, name: RuntimeStartupPhaseName) -> Iterator[None]:
        cut = self.start(name)
        try:
            yield
        finally:
            cut.stop()

    def record(self, name: RuntimeStartupPhaseName, start_ns: int, end_ns: int) -> None:
        if end_ns < start_ns:
            raise ValueError(
                "StartupTrace.record: end precedes start; "
                f"phase={name.value} start_ns={start_ns} end_ns={end_ns}"
            )
        with self._lock:
            self._started.add(name)
            self._phases.append(
                RuntimeStartupPhaseView(
                    name=name,
                    duration_ns=end_ns - start_ns,
                    start_ns=start_ns,
                    end_ns=end_ns,
                )
            )

    def snapshot(self) -> RuntimeStartupView:
        with self._lock:
            phases = tuple(self._phases)
        if not phases:
            return RuntimeStartupView(duration_ns=0, phases=())
        return RuntimeStartupView(
            duration_ns=max(item.end_ns for item in phases)
            - min(item.start_ns for item in phases),
            phases=phases,
        )

    def emit_host_spans(self) -> None:
        with self._lock:
            if self._host_emitted:
                return
            phases = tuple(self._phases)
            self._host_emitted = True
        if not phases:
            return
        logger.debug(
            "Host startup completed: total_ms={} phases=[{}]",
            round(
                (
                    max(item.end_ns for item in phases)
                    - min(item.start_ns for item in phases)
                )
                / 1e6,
                1,
            ),
            ", ".join(
                f"{item.name.value}={item.duration_ns / 1e6:.1f}ms" for item in phases
            ),
        )
        _emit_tree(
            root_name=_HOST_STARTUP_SPAN,
            root_start=min(item.start_ns for item in phases),
            root_end=max(item.end_ns for item in phases),
            children=tuple(
                (_PHASE_SPAN[item.name], item.start_ns, item.end_ns) for item in phases
            ),
        )

    def _open_for_adoption(self) -> bool:
        with self._lock:
            return not self._started

    def mark_cli_run_start(self) -> None:
        with self._lock:
            if self._cli_run_start_ns is None:
                self._cli_run_start_ns = self.timestamp_ns()

    def mark_first_inference(self) -> None:
        start, end = self._close_cli_run(self.timestamp_ns())
        if start is None or end is None:
            return
        _emit_span(_CLI_RUN_SPAN, start, end)

    def finish_cli_run(self) -> None:
        start, end = self._close_cli_run(self.timestamp_ns())
        if start is None or end is None:
            return
        _emit_span(_CLI_RUN_SPAN, start, end)

    def _close_cli_run(self, end_ns: int) -> tuple[int | None, int | None]:
        with self._lock:
            if self._cli_run_start_ns is None or self._cli_run_end_ns is not None:
                return None, None
            self._cli_run_end_ns = end_ns
            return self._cli_run_start_ns, end_ns


def _emit_tree(
    *,
    root_name: str,
    root_start: int,
    root_end: int,
    children: tuple[tuple[str, int, int], ...],
) -> None:
    tracer = get_tracer()
    parent = tracer.start_span(root_name, start_time=root_start)
    if not parent.is_recording():
        parent.end(end_time=root_end)
        return
    context = trace.set_span_in_context(parent)
    for name, start_ns, end_ns in children:
        child = tracer.start_span(name, context=context, start_time=start_ns)
        child.end(end_time=end_ns)
    parent.end(end_time=root_end)


def _emit_span(name: str, start_ns: int, end_ns: int) -> None:
    span = get_tracer().start_span(name, start_time=start_ns)
    span.end(end_time=end_ns)


@contextmanager
def startup_session() -> Iterator[StartupTrace]:
    """Begin a Host startup record, or adopt the empty CLI-owned one.

    An outer session with no Host phase yet is the local CLI wrap; nested Host
    composition records onto it. A sibling Host whose caller already started
    phases gets its own record, then restores the previous on close.
    """

    existing = _ACTIVE.get()
    if existing is not None and existing._open_for_adoption():
        yield existing
        return
    started = StartupTrace()
    token = _ACTIVE.set(started)
    try:
        yield started
    finally:
        try:
            started.finish_cli_run()
        finally:
            _ACTIVE.reset(token)


def active() -> StartupTrace:
    current = _ACTIVE.get()
    if current is None:
        raise RuntimeError(
            "startup.active: no StartupTrace session is bound; "
            "Host composition and local CLI run open startup_session()"
        )
    return current


def try_active() -> StartupTrace | None:
    return _ACTIVE.get()


__all__ = [
    "StartupTrace",
    "active",
    "startup_session",
    "try_active",
]
