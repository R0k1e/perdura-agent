"""What needs handling, derived from CodeRuns, Inferences, and diagnostics.

Failures are read off recorded outcomes, Operation errors, and stored runtime
diagnostics; nothing here interprets an error text. Occurrences collapse into
one group per Inference, kind, and subject, so a recurring failure is a count
rather than a repeated row. A failure that a later succeeded CodeRun of the
same Inference recovered, or that an Inference succeeded after, leaves the
projection; a failed CodeRun that names its failed Operations is one
Operation group, and one whose own code failed is left to the model that
submitted it. A failure a later succeeded Inference of the same Context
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
from perdura.app.archived_code_runs import archived_code_run
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.code_run_facts import code_run_facts
from perdura.app.code_run_views import stated_operations
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.contracts.dashboard.code_runs import DashboardCodeRunStatus
from perdura.infra.diagnostics.inference_usage import ContextHistoryPort
from perdura.kernel.context.archived_code_run import ArchivedCodeRun
from perdura.kernel.context.code_run_state import (
    FAILED_REQUEST_FINISH_REASON,
    InferenceTurnRecord,
    inference_public_id,
)
from perdura.kernel.context.inference_reading import (
    InferenceReadFacts,
    inference_read_facts,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.display_name import inference_displays
from perdura.primitive.identities import ContextId, InferenceAddress, OperationId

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
    inference_id: InferenceAddress | None
    inference_name: str | None
    subject: str
    summary: str
    occurred_at: float | None
    code_run_number: int | None
    code_run_id: str | None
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
    inference_id: InferenceAddress | None = None,
) -> tuple[AttentionGroupView, ...]:
    """Collect what needs handling across every Context, newest occurrence first.

    `host_runtime_id` names the running Host run, or None when no Host runs;
    `context_opened_at` says when that Host run last opened each Context.
    """
    if limit < 1:
        raise ValueError(
            "build_attention_view: limit must be >= 1; "
            f"actual={limit!r} context_id={context_id!r} inference_id={inference_id!r}"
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
                            and record.inference_id is None
                            and record.code
                            is RuntimeDiagnosticCode.CONTEXT_OWNER_FAILED
                        ),
                        set(),
                    )
                )
            observed_context_ids.add(selected_context_id)
            continue
        if inference_id is not None and context_id == selected_context_id:
            inference_id = state.code_runs.canonical_inference_address(inference_id)
        observed_context_ids.add(selected_context_id)
        occurrences.extend(
            await to_thread.run_sync(
                _context_occurrences, state, selected_context_id, diagnostics
            )
        )

    if context_id is None and inference_id is None:
        occurrences.extend(_unclaimed_diagnostics(diagnostics, observed_context_ids))

    selected = (
        occurrences
        if inference_id is None
        else [item for item in occurrences if item.inference_id == inference_id]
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
        str(inference_public_id(admission.origin)): display.name
        for admission, display in inference_displays(state)
    }
    facts = code_run_facts(state)
    occurrences = [
        *_code_run_occurrences(state, facts, run_names=run_names),
        *_inference_occurrences(state, run_names=run_names),
    ]
    occurrences.extend(
        _diagnostic_occurrences(
            diagnostics,
            context_id=context_id,
            run_names=run_names,
            run_phases={
                run.inference_id: run.phase for run in inference_read_facts(state)
            },
            native_executions={
                admission.origin.operation_id: inference_public_id(admission.origin)
                for admission, _ in inference_displays(state)
            },
            numbers={str(fact.code_run_id): fact.number for fact in facts},
        )
    )
    superseded = _superseded(state, facts)
    return [
        replace(occurrence, superseded=True) if superseded(occurrence) else occurrence
        for occurrence in occurrences
    ]


def _superseded(
    state: ContextState, facts: tuple[CodeRunFact, ...]
) -> Callable[[_Occurrence], bool]:
    """Whether a later Inference of this Context succeeded after an occurrence.

    An Inference succeeded when it settled succeeded, or when it has not failed
    or been cancelled and its latest CodeRun succeeded: a conversation that
    answered its message and waits for the next one. An occurrence an Inference
    owns is superseded by one admitted after it; one without an Inference by
    one that completed after it.
    """
    runs = inference_read_facts(state)
    position = {run.inference_id: index for index, run in enumerate(runs)}
    latest = {
        fact.inference_id: fact
        for fact in facts
        if fact.inference_id is not None and fact.settled
    }
    succeeded: list[tuple[int, float | None]] = []
    for index, run in enumerate(runs):
        if run.phase is RunPhase.SUCCEEDED:
            succeeded.append(
                (index, None if run.settled_at is None else float(run.settled_at))
            )
            continue
        fact = latest.get(run.inference_id)
        if (
            run.phase not in _UNRECOVERED_PHASES
            and fact is not None
            and fact.status is DashboardCodeRunStatus.SUCCEEDED
        ):
            succeeded.append((index, fact.settled_at))
    last_success = max((index for index, _ in succeeded), default=-1)
    last_completed = max((at for _, at in succeeded if at is not None), default=None)

    def superseded(occurrence: _Occurrence) -> bool:
        if occurrence.inference_id is not None:
            own = position.get(occurrence.inference_id)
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
        -1 if group.latest_code_run_number is None else group.latest_code_run_number,
    )


def _collapse(occurrences: list[_Occurrence]) -> list[AttentionGroupView]:
    grouped: dict[_GroupKey, list[_Occurrence]] = defaultdict(list)
    for occurrence in occurrences:
        key = (
            "" if occurrence.context_id is None else str(occurrence.context_id),
            "" if occurrence.inference_id is None else str(occurrence.inference_id),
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
        inference_id=newest.inference_id,
        inference_name=newest.inference_name,
        subject=newest.subject,
        summary=newest.summary,
        occurrence_count=len(members),
        first_occurred_at=min(clocks) if clocks else None,
        last_occurred_at=max(clocks) if clocks else None,
        latest_code_run_number=newest.code_run_number,
        latest_code_run_id=newest.code_run_id,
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
        inference_id=None,
        inference_name=None,
        subject=cause.value,
        summary=(
            f"Context {error.context_id} cannot open: {cause.value}"
            + (f" ({', '.join(plugins)})" if plugins else "")
        ),
        occurred_at=None,
        code_run_number=None,
        code_run_id=None,
        unavailable_context_id=error.context_id,
        cause=cause,
        plugins=plugins,
    )


def _occurrence_order(occurrence: _Occurrence) -> tuple[float, int]:
    return (
        float("-inf") if occurrence.occurred_at is None else occurrence.occurred_at,
        -1 if occurrence.code_run_number is None else occurrence.code_run_number,
    )


def _worst_severity(members: list[_Occurrence]) -> RuntimeDiagnosticSeverity:
    for member in members:
        if member.severity is RuntimeDiagnosticSeverity.ERROR:
            return RuntimeDiagnosticSeverity.ERROR
    return RuntimeDiagnosticSeverity.WARNING


def _outstanding_failures(
    state: ContextState, facts: tuple[CodeRunFact, ...]
) -> tuple[CodeRunFact, ...]:
    """The failed CodeRuns nothing of their own source recovered.

    Newest first: a CodeRun's source is its Inference, or the subscription
    that submitted it.
    """

    runs = {run.inference_id: run for run in inference_read_facts(state)}
    recovered: set[str] = set()
    outstanding: list[CodeRunFact] = []
    for fact in reversed(facts):
        source = str(fact.inference_id or fact.subscription_id)
        if fact.status is DashboardCodeRunStatus.SUCCEEDED:
            recovered.add(source)
        elif fact.failed and source not in recovered:
            run = None if fact.inference_id is None else runs.get(fact.inference_id)
            if run is None or not _succeeded_after(run, fact):
                outstanding.append(fact)
    return tuple(reversed(outstanding))


def _succeeded_after(run: InferenceReadFacts, fact: CodeRunFact) -> bool:
    # An Inference may end while its CodeRuns still run; it recovered only the
    # failures it could have read.
    return run.phase is RunPhase.SUCCEEDED and (
        run.settled_at is None
        or fact.settled_at is None
        or run.settled_at > fact.settled_at
    )


def _code_run_occurrences(
    state: ContextState,
    facts: tuple[CodeRunFact, ...],
    *,
    run_names: dict[str, str],
) -> list[_Occurrence]:
    found: list[_Occurrence] = []
    for fact in _outstanding_failures(state, facts):
        occurrence = _Occurrence(
            kind=AttentionKind.OPERATION_FAILURE,
            severity=RuntimeDiagnosticSeverity.ERROR,
            context_id=fact.context_id,
            inference_id=fact.inference_id,
            inference_name=run_names.get(str(fact.inference_id)),
            subject="",
            summary="",
            occurred_at=fact.settled_at,
            code_run_number=fact.number,
            code_run_id=str(fact.code_run_id),
        )
        archived = archived_code_run(state, str(fact.code_run_id))
        if archived is not None:
            found.extend(_released_occurrences(archived, fact.turn, occurrence))
            continue
        # What its code raised is not listed: the submitting model reads it and
        # answers it.
        found.extend(
            replace(occurrence, subject=operation.name, summary=operation.error_summary)
            for operation in stated_operations(state, fact)
            if operation.error_summary is not None
        )
    return found


def _released_occurrences(
    archived: ArchivedCodeRun,
    turn: InferenceTurnRecord | None,
    occurrence: _Occurrence,
) -> tuple[_Occurrence, ...]:
    """What stood in attention for a Step when its build stopped.

    Its failed calls, or else the error it ended with. What the upgrade itself
    settled asked for nothing before: a Step it closed holds no error, and the
    Operations it closed are not among the recorded calls.
    """

    failed = tuple(
        replace(occurrence, subject=call.name, summary=call.error)
        for call in archived.tool_calls
        if call.error is not None
    )
    if failed or archived.error is None:
        return failed
    request = (
        turn
        if turn is not None and turn.finish_reason == FAILED_REQUEST_FINISH_REASON
        else None
    )
    return (
        replace(
            occurrence,
            kind=AttentionKind.CODE_RUN_ERROR,
            subject=archived.error.summary,
            summary=archived.error.summary,
            error_category=archived.error.category,
            failure_code=archived.error.failure_code,
            provider_code=ProviderErrorCode(request.failure_codes[-1])
            if request is not None and request.failure_codes
            else None,
            attempts=None if request is None else len(request.usages),
        ),
    )


def _inference_occurrences(
    state: ContextState, *, run_names: dict[str, str]
) -> list[_Occurrence]:
    """The native Inferences that failed.

    A released build listed the failed Step of a Run, never the Run itself.
    """

    released = {
        inference_public_id(admission.origin)
        for admission in state.code_runs.admissions
        if admission.origin.run_id is not None
    }
    found: list[_Occurrence] = []
    for run in inference_read_facts(state):
        inference_id = run.inference_id
        error = run.error
        if (
            run.phase is not RunPhase.FAILED
            or error is None
            or inference_id in released
        ):
            continue
        failure = error.model_failure
        found.append(
            _Occurrence(
                kind=AttentionKind.INFERENCE_ERROR,
                severity=RuntimeDiagnosticSeverity.ERROR,
                context_id=state.record.context_id,
                inference_id=inference_id,
                inference_name=run_names.get(str(inference_id)),
                subject=error.developer.summary,
                summary=error.developer.summary,
                occurred_at=run.settled_at,
                code_run_number=None,
                code_run_id=None,
                error_category=error.category.value,
                provider_code=None if failure is None else failure.code,
                attempts=None if failure is None else failure.attempts,
            )
        )
    return found


def _diagnostic_outstanding(
    record: RuntimeDiagnosticRecord,
    *,
    inference_id: InferenceAddress | None,
    run_phases: dict[InferenceAddress, RunPhase],
) -> bool:
    if record.severity is not RuntimeDiagnosticSeverity.ERROR:
        return True
    if inference_id is None:
        return True
    return run_phases.get(inference_id) is not RunPhase.SUCCEEDED


def _diagnostic_occurrences(
    diagnostics: tuple[RuntimeDiagnosticRecord, ...],
    *,
    context_id: ContextId,
    run_names: dict[str, str],
    run_phases: dict[InferenceAddress, RunPhase],
    native_executions: dict[OperationId, InferenceAddress],
    numbers: dict[str, int],
) -> list[_Occurrence]:
    return [
        _Occurrence(
            kind=AttentionKind.DIAGNOSTIC,
            severity=record.severity,
            context_id=context_id,
            inference_id=inference_id,
            inference_name=run_names.get(str(inference_id)),
            subject=record.code.value,
            summary=record.summary,
            occurred_at=record.occurred_at,
            code_run_number=numbers.get(str(record.code_run_id)),
            code_run_id=record.code_run_id,
            diagnostic_code=record.code,
            provider_code=_provider_code(record),
        )
        for record in diagnostics
        if record.context_id == context_id
        for inference_id in (
            # An Inference's Operation names it under its public address.
            record.inference_id
            if record.operation_id is None
            else native_executions.get(record.operation_id, record.inference_id),
        )
        if _diagnostic_outstanding(
            record, inference_id=inference_id, run_phases=run_phases
        )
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
            inference_id=record.inference_id,
            inference_name=None,
            subject=record.code.value,
            summary=record.summary,
            occurred_at=record.occurred_at,
            code_run_number=None,
            code_run_id=record.code_run_id,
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


__all__ = ["ContextOpenedAt", "build_attention_view"]
