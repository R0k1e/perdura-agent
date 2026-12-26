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
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from functools import partial
from typing import Protocol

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
from perdura.app.code_run_facts import code_run_fact
from perdura.app.code_run_views import stated_operations
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.diagnostics.inference_usage import ContextHistoryPort
from perdura.kernel.context.archived_code_run import ArchivedCodeRun
from perdura.kernel.context.code_run_state import (
    FAILED_REQUEST_FINISH_REASON,
    CodeRunOutcome,
    CodeRunRecord,
    CodeRunSettlement,
    InferenceAdmission,
    InferencePhase,
    InferenceTurnRecord,
    code_run_source,
    inference_public_id,
)
from perdura.kernel.context.flag_rows import refused_inputs, waits_for_new_work
from perdura.kernel.context.lost_inferences import damaged_inferences
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    DELEGATION,
    INFERENCE,
    context_of,
    shown_inference,
)
from perdura.kernel.inbox.damaged_inputs import lost_inputs
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.kernel.run.display_name import InferenceDisplays
from perdura.primitive.identities import ContextId, InferenceAddress

_UNRECOVERED_PHASES = frozenset({InferencePhase.FAILED, InferencePhase.CANCELLED})


class AttentionReadPort(ContextHistoryPort, Protocol):
    def require_available(self, context_id: ContextId) -> None:
        """Refuse, with the cause, a Context whose owner is known to have failed."""
        ...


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
    runtime: AttentionReadPort,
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
            runtime.require_available(selected_context_id)
            found, inference_id = await runtime.read(
                selected_context_id,
                partial(
                    _context_occurrences,
                    diagnostics=diagnostics,
                    inference_id=inference_id,
                ),
            )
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
        observed_context_ids.add(selected_context_id)
        occurrences.extend(found)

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
        if host_runtime_id is not None and record.host_runtime_id != host_runtime_id:
            # A later Host run may leave the Context at rest and never open it.
            return False
        opened_at = context_opened_at(record.context_id)
        return opened_at is None or opened_at < record.occurred_at
    return True


def _context_occurrences(
    rows: ContextRows,
    *,
    diagnostics: tuple[RuntimeDiagnosticRecord, ...],
    inference_id: InferenceAddress | None,
) -> tuple[list[_Occurrence], InferenceAddress | None]:
    """What this Context needs handled, and the shown address of `inference_id`."""

    inferences = _Inferences(rows)
    occurrences = [
        *_code_run_occurrences(rows, inferences),
        *_inference_occurrences(rows, inferences),
        *_diagnostic_occurrences(rows, inferences, diagnostics),
        *_waiting_occurrences(rows),
    ]
    superseded = _superseded(rows, inferences)
    selected = None if inference_id is None else inferences.at(inference_id)
    return (
        [
            replace(occurrence, superseded=True)
            # An input still waits however much succeeded beside it.
            if occurrence.kind is not AttentionKind.INPUT_WAITS
            and superseded(occurrence)
            else occurrence
            for occurrence in occurrences
        ],
        inference_id if selected is None else inference_public_id(selected.origin),
    )


class _Inferences:
    """The Inferences the failures of one Context name, each read once."""

    def __init__(self, rows: RowReader) -> None:
        self._rows = rows
        self._displays = InferenceDisplays(rows)
        self._held: dict[str, InferenceAdmission | None] = {}
        self._names: dict[str, str] = {}

    def at(self, address: InferenceAddress | None) -> InferenceAdmission | None:
        if address is None:
            return None
        if address not in self._held:
            self._held[address] = shown_inference(self._rows, address)
        return self._held[address]

    def phase(self, address: InferenceAddress | None) -> InferencePhase | None:
        admission = self.at(address)
        lifecycle = None if admission is None else admission.lifecycle
        return None if lifecycle is None else lifecycle.phase

    def name(self, address: InferenceAddress | None) -> str | None:
        admission = self.at(address)
        if admission is None:
            return None
        identity = str(admission.origin.operation_id)
        if identity not in self._names:
            self._names[identity] = self._displays.of(admission).name
        return self._names[identity]

    def number(self, address: InferenceAddress) -> int | None:
        """Where it stands in the order the Context admitted them."""

        admission = self.at(address)
        return (
            None
            if admission is None
            else self._rows.number(INFERENCE, str(admission.origin.operation_id))
        )


def _superseded(
    rows: RowReader, inferences: _Inferences
) -> Callable[[_Occurrence], bool]:
    """Whether a later Inference of this Context succeeded after an occurrence.

    An Inference succeeded when it settled succeeded, or when it has not failed
    or been cancelled and its latest CodeRun succeeded: a conversation that
    answered its message and waits for the next one. An occurrence an Inference
    owns is superseded by one admitted after it; one without an Inference by
    one that completed after it.
    """
    last = _last_success(rows)

    def superseded(occurrence: _Occurrence) -> bool:
        if last is None:
            return False
        number, completed_at = last
        if occurrence.inference_id is not None:
            own = inferences.number(occurrence.inference_id)
            return own is not None and own < number
        return (
            occurrence.occurred_at is not None and occurrence.occurred_at < completed_at
        )

    return superseded


def _last_success(rows: RowReader) -> tuple[int, float] | None:
    """The newest Inference that succeeded, and when it completed."""

    before: int | None = None
    while page := rows.sound(
        INFERENCE, RowPage(before=before, limit=1, newest_first=True)
    ):
        before, admission = page[0]
        lifecycle = admission.lifecycle
        if lifecycle is None or lifecycle.phase in _UNRECOVERED_PHASES:
            continue
        if (
            lifecycle.phase is InferencePhase.SUCCEEDED
            and lifecycle.settled_at is not None
        ):
            return before, float(lifecycle.settled_at)
        for record, settlement in _newest_code_runs(
            rows, str(admission.origin.operation_id)
        ):
            if settlement is None or record.settled_at is None:
                continue
            if settlement.outcome is CodeRunOutcome.SUCCEEDED:
                return before, float(record.settled_at)
            break
    return None


def _newest_code_runs(
    rows: RowReader, source: str
) -> Iterator[tuple[CodeRunRecord, CodeRunSettlement | None]]:
    """The CodeRuns of one source, newest first, each with its end."""

    before: int | None = None
    while page := rows.page(
        CODE_RUN_RECORD,
        RowPage(lookup=("source", source), before=before, limit=1, newest_first=True),
    ):
        before, record = page[0]
        yield record, rows.get(CODE_RUN_SETTLEMENT, str(record.code_run_id))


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
    rows: RowReader, inferences: _Inferences
) -> tuple[CodeRunFact, ...]:
    """The failed CodeRuns nothing of their own source recovered, by number.

    A CodeRun's source is its Inference, or the subscription that submitted it.
    """

    sources = {
        code_run_source(record)
        for _number, (code_run_id,) in rows.keys(CODE_RUN_SETTLEMENT, "failed", "1")
        if (record := rows.get(CODE_RUN_RECORD, code_run_id)) is not None
    }
    outstanding: list[CodeRunFact] = []
    for source in sources:
        for record, settlement in _newest_code_runs(rows, source):
            if settlement is None:
                continue
            if settlement.outcome is CodeRunOutcome.SUCCEEDED:
                break
            fact = code_run_fact(rows, record)
            if fact.failed and not _succeeded_after(
                inferences.at(fact.inference_id), fact
            ):
                outstanding.append(fact)
    return tuple(sorted(outstanding, key=lambda fact: fact.number))


def _succeeded_after(admission: InferenceAdmission | None, fact: CodeRunFact) -> bool:
    # An Inference may end while its CodeRuns still run; it recovered only the
    # failures it could have read.
    lifecycle = None if admission is None else admission.lifecycle
    return (
        lifecycle is not None
        and lifecycle.phase is InferencePhase.SUCCEEDED
        and (
            lifecycle.settled_at is None
            or fact.settled_at is None
            or lifecycle.settled_at > fact.settled_at
        )
    )


def _code_run_occurrences(
    rows: RowReader, inferences: _Inferences
) -> list[_Occurrence]:
    found: list[_Occurrence] = []
    for fact in _outstanding_failures(rows, inferences):
        occurrence = _Occurrence(
            kind=AttentionKind.OPERATION_FAILURE,
            severity=RuntimeDiagnosticSeverity.ERROR,
            context_id=fact.context_id,
            inference_id=fact.inference_id,
            inference_name=inferences.name(fact.inference_id),
            subject="",
            summary="",
            occurred_at=fact.settled_at,
            code_run_number=fact.number,
            code_run_id=str(fact.code_run_id),
        )
        archived = archived_code_run(rows, str(fact.code_run_id))
        if archived is not None:
            found.extend(_released_occurrences(archived, fact.turn, occurrence))
            continue
        # What its code raised is not listed: the submitting model reads it and
        # answers it.
        found.extend(
            replace(occurrence, subject=operation.name, summary=operation.error_summary)
            for operation in stated_operations(rows, fact)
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
    rows: RowReader, inferences: _Inferences
) -> list[_Occurrence]:
    """The native Inferences that failed.

    A released build listed the failed Step of a Run, never the Run itself.
    """

    found: list[_Occurrence] = []
    for admission in rows.sound_where(INFERENCE, "phase", InferencePhase.FAILED.value):
        lifecycle = admission.lifecycle
        error = None if lifecycle is None else lifecycle.failure
        if lifecycle is None or error is None or admission.origin.run_id is not None:
            continue
        inference_id = inference_public_id(admission.origin)
        failure = error.model_failure
        found.append(
            _Occurrence(
                kind=AttentionKind.INFERENCE_ERROR,
                severity=RuntimeDiagnosticSeverity.ERROR,
                context_id=admission.context_id,
                inference_id=inference_id,
                inference_name=inferences.name(inference_id),
                subject=error.developer.summary,
                summary=error.developer.summary,
                occurred_at=lifecycle.settled_at,
                code_run_number=None,
                code_run_id=None,
                error_category=error.category.value,
                provider_code=None if failure is None else failure.code,
                attempts=None if failure is None else failure.attempts,
            )
        )
    return found


def _why_it_waits(rows: RowReader, entry: InboxEntry, damage: StoredRowInvalid) -> str:
    if damage.kind == DELEGATION.name:
        return "What a delegated task sent back is not used"
    if waits_for_new_work(rows, entry):
        return (
            "An input waits until the Agent works again: write it a new message, "
            "and it reads both"
        )
    return "An input of the Agent is not answered, for its permissions are unknown"


def _waiting_occurrences(rows: RowReader) -> list[_Occurrence]:
    """What starts nothing until a damaged record reads again, by that record."""

    waits: list[tuple[StoredRowInvalid, float | None, str]] = [
        (damage, float(entry.at), _why_it_waits(rows, entry, damage))
        for entry, damage in refused_inputs(rows)
    ]
    waits += [
        (damage, None, "An input of the Agent is not answered")
        for damage in lost_inputs(rows)
    ]
    held = {damage.key for damage, _at, _what in waits}
    waits += [
        (damage, None, "What this inference took and did not answer was asked again")
        for damage in damaged_inferences(rows)
        if damage.key not in held
    ]
    waits += [
        (record, None, "What a delegated task sends back will not be used")
        for _number, record in rows.readable(
            DELEGATION, RowPage(lookup=DELEGATION.unfinished)
        )
        if isinstance(record, StoredRowInvalid) and record.key not in held
    ]
    return [
        _Occurrence(
            kind=AttentionKind.INPUT_WAITS,
            severity=RuntimeDiagnosticSeverity.ERROR,
            context_id=context_of(rows).context_id,
            inference_id=None,
            inference_name=None,
            subject=damage.key,
            summary=f"{what}: the stored {damage.kind} {damage.key} is damaged",
            occurred_at=at,
            code_run_number=None,
            code_run_id=None,
        )
        for damage, at, what in waits
    ]


def _diagnostic_occurrences(
    rows: RowReader,
    inferences: _Inferences,
    diagnostics: tuple[RuntimeDiagnosticRecord, ...],
) -> list[_Occurrence]:
    context_id = context_of(rows).context_id
    found: list[_Occurrence] = []
    for record in diagnostics:
        if record.context_id != context_id:
            continue
        # An Inference's Operation names it under its public address.
        ran = (
            None
            if record.operation_id is None
            else rows.sound_row(INFERENCE, str(record.operation_id))
        )
        inference_id = (
            record.inference_id if ran is None else inference_public_id(ran.origin)
        )
        if (
            record.severity is RuntimeDiagnosticSeverity.ERROR
            and inferences.phase(inference_id) is InferencePhase.SUCCEEDED
        ):
            continue
        code_run = (
            None
            if record.code_run_id is None
            else rows.get(CODE_RUN_RECORD, str(record.code_run_id))
        )
        found.append(
            _Occurrence(
                kind=AttentionKind.DIAGNOSTIC,
                severity=record.severity,
                context_id=context_id,
                inference_id=inference_id,
                inference_name=inferences.name(inference_id),
                subject=record.code.value,
                summary=record.summary,
                occurred_at=record.occurred_at,
                code_run_number=None if code_run is None else code_run.seq,
                code_run_id=record.code_run_id,
                diagnostic_code=record.code,
                provider_code=_provider_code(record),
            )
        )
    return found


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


__all__ = ["AttentionReadPort", "ContextOpenedAt", "build_attention_view"]
