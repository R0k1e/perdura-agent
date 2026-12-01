"""What needs handling, derived from recorded Steps, Tool calls, and diagnostics.

Failures are read off typed terminal kinds, canonical `ToolCallRecord` errors,
and stored runtime diagnostics. Nothing here interprets a status string: a Step
that failed says so in its terminal, and a Tool call that failed says so in its
canonical record. Occurrences collapse into one group per Run, kind, and
subject, so a recurring failure is a count rather than a repeated row. A
failure that a later completed Step or a succeeded execution recovered leaves
the projection; a failed Step that already names its tool errors is one
tool-failure group. A failure a later succeeded Run of the same Context
superseded stays listed as history and no longer counts as needing handling;
outstanding groups list before history, so a page limit never drops one for a
superseded group.

A stored diagnostic says what was true when it was recorded. A Host-level one,
owned by no Context, counts only for the Host run that recorded it: a heartbeat
another Host run missed says nothing about this one. A Context residency
failure counts until that Context next opens.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace

from anyio import to_thread
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.observability import (
    AttentionGroupView,
    AttentionKind,
    ContextUnavailableCause,
)
from perdura.abi.plugin.provider_usage import ProviderErrorCode
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticRecord,
    RuntimeDiagnosticSeverity,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.diagnostics.inference_usage import ContextHistoryPort
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    StepTerminalKind,
)
from perdura.kernel.run.display_name import run_displays
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import ContextId, RunId, StepId

_FAILED_TERMINALS = frozenset({StepTerminalKind.FAILED, StepTerminalKind.ERROR})
_UNRECOVERED_PHASES = frozenset({RunPhase.FAILED, RunPhase.CANCELLED})

type ContextOpenedAt = Callable[[ContextId], float | None]
"""When this Host run last opened a Context, or None while it has not."""


def _never_opened(_context_id: ContextId) -> float | None:
    return None


@dataclass(frozen=True)
class _Occurrence:
    """One observed failure, before occurrences of the same subject collapse."""

    kind: AttentionKind
    severity: RuntimeDiagnosticSeverity
    context_id: ContextId | None
    run_id: RunId | None
    run_name: str | None
    subject: str
    summary: str
    occurred_at: float | None
    step_seq: int | None
    step_id: StepId | None
    unavailable_context_id: ContextId | None = None
    cause: ContextUnavailableCause | None = None
    plugins: tuple[str, ...] = ()
    diagnostic_code: RuntimeDiagnosticCode | None = None
    error_category: str | None = None
    failure_code: str | None = None
    provider_code: ProviderErrorCode | None = None
    attempts: int | None = None
    superseded: bool = False


type _GroupKey = tuple[str, str, AttentionKind, str]


async def build_attention_view(
    runtime: ContextHistoryPort,
    *,
    diagnostics: tuple[RuntimeDiagnosticRecord, ...],
    limit: int,
    host_runtime_id: str | None,
    context_opened_at: ContextOpenedAt = _never_opened,
    context_id: ContextId | None = None,
    run_id: RunId | None = None,
) -> tuple[AttentionGroupView, ...]:
    """Collect what needs handling across every Context, newest occurrence first.

    `host_runtime_id` names the running Host run, or None when no Host runs;
    `context_opened_at` says when that Host run last opened each Context.
    """
    if limit < 1:
        raise ValueError(
            "build_attention_view: limit must be >= 1; "
            f"actual={limit!r} context_id={context_id!r} run_id={run_id!r}"
        )
    diagnostics = tuple(
        record
        for record in diagnostics
        if _still_true(
            record,
            host_runtime_id=host_runtime_id,
            context_opened_at=context_opened_at,
        )
    )
    selected_context_ids = (
        (context_id,) if context_id is not None else runtime.context_ids()
    )
    occurrences: list[_Occurrence] = []
    observed_context_ids: set[ContextId] = set()

    for selected_context_id in selected_context_ids:
        try:
            state = await runtime.snapshot(selected_context_id)
        except ContextRuntimeUnavailableError as error:
            # An owner that cannot open, or whose parent cannot, is itself
            # something to handle; it never hides every other Context.
            occurrences.append(_unavailable_occurrence(selected_context_id, error))
            if error.context_id == selected_context_id:
                occurrences.extend(
                    _unclaimed_diagnostics(
                        tuple(
                            record
                            for record in diagnostics
                            if record.context_id == selected_context_id
                            and record.run_id is None
                            and record.code
                            is RuntimeDiagnosticCode.CONTEXT_OWNER_FAILED
                        ),
                        set(),
                    )
                )
            observed_context_ids.add(selected_context_id)
            continue
        observed_context_ids.add(selected_context_id)
        occurrences.extend(
            await to_thread.run_sync(
                _context_occurrences, state, selected_context_id, diagnostics
            )
        )

    if context_id is None and run_id is None:
        occurrences.extend(_unclaimed_diagnostics(diagnostics, observed_context_ids))

    selected = (
        occurrences
        if run_id is None
        else [item for item in occurrences if item.run_id == run_id]
    )
    groups = _collapse(selected)
    groups.sort(
        key=lambda group: (not group.superseded, *_recency(group)), reverse=True
    )
    return tuple(groups[:limit])


def _still_true(
    record: RuntimeDiagnosticRecord,
    *,
    host_runtime_id: str | None,
    context_opened_at: ContextOpenedAt,
) -> bool:
    if record.context_id is None:
        return host_runtime_id is not None and record.host_runtime_id == host_runtime_id
    if record.code is RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED:
        opened_at = context_opened_at(record.context_id)
        return opened_at is None or opened_at < record.occurred_at
    return True


def _context_occurrences(
    state: ContextState,
    context_id: ContextId,
    diagnostics: tuple[RuntimeDiagnosticRecord, ...],
) -> list[_Occurrence]:
    run_names = {
        str(run.invocation.run_id): display.name for run, display in run_displays(state)
    }
    occurrences = [
        occurrence
        for step in state.steps
        for occurrence in _step_occurrences(
            state, step, context_id=context_id, run_names=run_names
        )
    ]
    occurrences.extend(
        _diagnostic_occurrences(
            diagnostics,
            context_id=context_id,
            run_names=run_names,
            run_phases={run.invocation.run_id: run.phase for run in state.runs},
            step_index={step.step_id: int(step.seq) for step in state.steps},
        )
    )
    superseded = _superseded(state)
    return [
        replace(occurrence, superseded=True) if superseded(occurrence) else occurrence
        for occurrence in occurrences
    ]


def _superseded(state: ContextState) -> Callable[[_Occurrence], bool]:
    """Whether a later Run of this Context succeeded after an occurrence.

    A Run succeeded when it settled succeeded, or when it has not failed or
    been cancelled and its latest Step completed: a conversation's Run that
    answered its message and waits for the next one. A Run-owned occurrence is
    superseded by such a Run admitted after its own; one without a Run by such
    a Run that completed after it.
    """
    position = {run.invocation.run_id: index for index, run in enumerate(state.runs)}
    latest: dict[RunId, StepProjection] = {}
    for step in state.steps:
        if step.terminal is not None:
            latest[step.run_id] = step
    succeeded: list[tuple[int, float | None]] = []
    for index, run in enumerate(state.runs):
        if run.phase is RunPhase.SUCCEEDED:
            succeeded.append(
                (index, None if run.settled_at is None else float(run.settled_at))
            )
            continue
        step = latest.get(run.invocation.run_id)
        if (
            run.phase not in _UNRECOVERED_PHASES
            and step is not None
            and step.terminal is not None
            and step.terminal.kind is StepTerminalKind.COMPLETED
        ):
            succeeded.append(
                (index, None if step.terminal_at is None else float(step.terminal_at))
            )
    last_success = max((index for index, _ in succeeded), default=-1)
    last_completed = max((at for _, at in succeeded if at is not None), default=None)

    def superseded(occurrence: _Occurrence) -> bool:
        if occurrence.run_id is not None:
            own = position.get(occurrence.run_id)
            return own is not None and own < last_success
        return (
            last_completed is not None
            and occurrence.occurred_at is not None
            and occurrence.occurred_at < last_completed
        )

    return superseded


def _recency(group: AttentionGroupView) -> tuple[float, int]:
    # A group with no clock sorts oldest rather than jumping to the top.
    return (
        float("-inf") if group.last_occurred_at is None else group.last_occurred_at,
        -1 if group.latest_step_seq is None else group.latest_step_seq,
    )


def _collapse(occurrences: list[_Occurrence]) -> list[AttentionGroupView]:
    grouped: dict[_GroupKey, list[_Occurrence]] = defaultdict(list)
    for occurrence in occurrences:
        key = (
            "" if occurrence.context_id is None else str(occurrence.context_id),
            "" if occurrence.run_id is None else str(occurrence.run_id),
            occurrence.kind,
            occurrence.subject,
        )
        grouped[key].append(occurrence)
    return [_group(members) for members in grouped.values()]


def _group(members: list[_Occurrence]) -> AttentionGroupView:
    ordered = sorted(members, key=_occurrence_order)
    newest = ordered[-1]
    clocks = [item.occurred_at for item in members if item.occurred_at is not None]
    return AttentionGroupView(
        kind=newest.kind,
        severity=_worst_severity(members),
        context_id=newest.context_id,
        run_id=newest.run_id,
        run_name=newest.run_name,
        subject=newest.subject,
        summary=newest.summary,
        occurrence_count=len(members),
        first_occurred_at=min(clocks) if clocks else None,
        last_occurred_at=max(clocks) if clocks else None,
        latest_step_seq=newest.step_seq,
        latest_step_id=newest.step_id,
        unavailable_context_id=newest.unavailable_context_id,
        cause=newest.cause,
        plugins=newest.plugins or None,
        diagnostic_code=newest.diagnostic_code,
        error_category=newest.error_category,
        failure_code=newest.failure_code,
        provider_code=newest.provider_code,
        attempts=newest.attempts,
        superseded=newest.superseded,
    )


def _unavailable_occurrence(
    context_id: ContextId, error: ContextRuntimeUnavailableError
) -> _Occurrence:
    if error.context_id != context_id:
        cause = ContextUnavailableCause.PARENT_UNAVAILABLE
        plugins: tuple[str, ...] = ()
    else:
        cause = error.cause or ContextUnavailableCause.OWNER_FAILED
        plugins = error.plugins
    return _Occurrence(
        kind=AttentionKind.CONTEXT_UNAVAILABLE,
        severity=RuntimeDiagnosticSeverity.ERROR,
        context_id=context_id,
        run_id=None,
        run_name=None,
        subject=cause.value,
        summary=(
            f"Context {error.context_id} cannot open: {cause.value}"
            + (f" ({', '.join(plugins)})" if plugins else "")
        ),
        occurred_at=None,
        step_seq=None,
        step_id=None,
        unavailable_context_id=error.context_id,
        cause=cause,
        plugins=plugins,
    )


def _occurrence_order(occurrence: _Occurrence) -> tuple[float, int]:
    return (
        float("-inf") if occurrence.occurred_at is None else occurrence.occurred_at,
        -1 if occurrence.step_seq is None else occurrence.step_seq,
    )


def _worst_severity(members: list[_Occurrence]) -> RuntimeDiagnosticSeverity:
    for member in members:
        if member.severity is RuntimeDiagnosticSeverity.ERROR:
            return RuntimeDiagnosticSeverity.ERROR
    return RuntimeDiagnosticSeverity.WARNING


def _step_failure_outstanding(state: ContextState, step: StepProjection) -> bool:
    if state.run(step.run_id).phase is RunPhase.SUCCEEDED:
        return False
    if step.terminal is not None and step.terminal.kind is StepTerminalKind.COMPLETED:
        return False
    step_seq = int(step.seq)
    return not any(
        other.run_id == step.run_id
        and int(other.seq) > step_seq
        and other.terminal is not None
        and other.terminal.kind is StepTerminalKind.COMPLETED
        for other in state.steps
    )


def _step_occurrences(
    state: ContextState,
    step: StepProjection,
    *,
    context_id: ContextId,
    run_names: dict[str, str],
) -> list[_Occurrence]:
    if not _step_failure_outstanding(state, step):
        return []
    operations = state.operations.submitted_by_step(step.step_id)
    occurred_at = _last_terminal_clock(operations)
    step_seq = int(step.seq)
    found: list[_Occurrence] = []
    if step.execution is not None:
        for tool_call in step.execution.tool_calls:
            if tool_call.error is None:
                continue
            found.append(
                _Occurrence(
                    kind=AttentionKind.TOOL_FAILURE,
                    severity=RuntimeDiagnosticSeverity.ERROR,
                    context_id=context_id,
                    run_id=step.run_id,
                    run_name=run_names.get(str(step.run_id)),
                    subject=tool_call.tool_name,
                    summary=tool_call.error,
                    # The Tool call carries a duration, not a wall clock, so the
                    # owning Step's syscall clock dates it — the same clock its
                    # Step error would be dated by.
                    occurred_at=occurred_at,
                    step_seq=step_seq,
                    step_id=step.step_id,
                )
            )
    terminal = step.terminal
    if not found and terminal is not None and terminal.kind in _FAILED_TERMINALS:
        summary = (
            terminal.kind.value
            if terminal.error is None
            else terminal.error.developer.summary
        )
        error = terminal.error
        model_failure = None if error is None else error.model_failure
        found.append(
            _Occurrence(
                kind=AttentionKind.STEP_ERROR,
                severity=RuntimeDiagnosticSeverity.ERROR,
                context_id=context_id,
                run_id=step.run_id,
                run_name=run_names.get(str(step.run_id)),
                subject=summary,
                summary=summary,
                occurred_at=occurred_at,
                step_seq=step_seq,
                step_id=step.step_id,
                error_category=None if error is None else error.category.value,
                failure_code=None
                if error is None or error.failure_code is None
                else str(error.failure_code),
                provider_code=None if model_failure is None else model_failure.code,
                attempts=None if model_failure is None else model_failure.attempts,
            )
        )
    return found


def _diagnostic_outstanding(
    record: RuntimeDiagnosticRecord, *, run_phases: dict[RunId, RunPhase]
) -> bool:
    if record.severity is not RuntimeDiagnosticSeverity.ERROR:
        return True
    if record.run_id is None:
        return True
    return run_phases.get(record.run_id) is not RunPhase.SUCCEEDED


def _diagnostic_occurrences(
    diagnostics: tuple[RuntimeDiagnosticRecord, ...],
    *,
    context_id: ContextId,
    run_names: dict[str, str],
    run_phases: dict[RunId, RunPhase],
    step_index: dict[StepId, int],
) -> list[_Occurrence]:
    return [
        _Occurrence(
            kind=AttentionKind.DIAGNOSTIC,
            severity=record.severity,
            context_id=context_id,
            run_id=record.run_id,
            run_name=run_names.get(str(record.run_id)),
            subject=record.code.value,
            summary=record.summary,
            occurred_at=record.occurred_at,
            step_seq=None if record.step_id is None else step_index.get(record.step_id),
            step_id=record.step_id,
            diagnostic_code=record.code,
            provider_code=_provider_code(record),
        )
        for record in diagnostics
        if record.context_id == context_id
        and _diagnostic_outstanding(record, run_phases=run_phases)
    ]


def _unclaimed_diagnostics(
    diagnostics: tuple[RuntimeDiagnosticRecord, ...],
    observed_context_ids: set[ContextId],
) -> list[_Occurrence]:
    return [
        _Occurrence(
            kind=AttentionKind.DIAGNOSTIC,
            severity=record.severity,
            context_id=record.context_id,
            run_id=record.run_id,
            run_name=None,
            subject=record.code.value,
            summary=record.summary,
            occurred_at=record.occurred_at,
            step_seq=None,
            step_id=record.step_id,
            diagnostic_code=record.code,
            provider_code=_provider_code(record),
        )
        for record in diagnostics
        if record.context_id not in observed_context_ids
    ]


def _provider_code(record: RuntimeDiagnosticRecord) -> ProviderErrorCode | None:
    """The provider code an inference diagnostic recorded, as its closed value."""
    if record.provider_code is None:
        return None
    try:
        return ProviderErrorCode(record.provider_code)
    except ValueError:
        return None


def _last_terminal_clock(operations: tuple[OperationRecord, ...]) -> float | None:
    clocks = [
        float(operation.terminal_at)
        for operation in operations
        if operation.terminal_at is not None
    ]
    if not clocks:
        return None
    return max(clocks)


__all__ = ["ContextOpenedAt", "build_attention_view"]
