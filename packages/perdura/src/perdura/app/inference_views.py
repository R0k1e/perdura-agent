"""One Inference as the Dashboard states it, from its rows."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import NamedTuple

from perdura.abi.plugin.channel import UnreadableRecord
from perdura.app.model_failure_view import dashboard_model_failure
from perdura.contracts.dashboard.inference_configuration import (
    DashboardInferenceConfigurationView,
    DashboardInferencePermissionSnapshotView,
    DashboardInferencePluginSnapshotView,
    DashboardInferenceSecretSnapshotView,
    DashboardInferenceSettingOriginView,
)
from perdura.contracts.dashboard.inferences import (
    DashboardInferenceDetailView,
    DashboardInferenceFailureCause,
    DashboardInferenceLimit,
    DashboardInferenceListView,
    DashboardInferenceNameSource,
    DashboardInferenceNamingUsageView,
    DashboardInferencePhase,
    DashboardInferenceSummaryView,
)
from perdura.contracts.dashboard.model_failure import DashboardModelFailureView
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.kernel.context.code_run_state import (
    InferenceAdmission,
    TurnFigures,
    inference_public_id,
)
from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    INFERENCE,
    TURN,
    addressed_inference,
)
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.kernel.run.display_name import InferenceDisplays, RunDisplay
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.name_record import RunNameRecord
from perdura.primitive.identities import InferenceAddress, OccurredAt

_FAILURE_LINE_CHARS = 320

type Redact = Callable[[str], str]
"""Take what a person must not see out of the text of a failure."""


def inference_list(
    rows: ContextRows, *, redact: Redact, observed_at: OccurredAt
) -> DashboardInferenceListView:
    """Every Inference, the newest first, in the order they were admitted."""

    held = [row for _number, row in rows.readable(INFERENCE, RowPage())]
    admitted = [
        row
        for row in held
        if not isinstance(row, StoredRowInvalid) and row.lifecycle is not None
    ]
    return DashboardInferenceListView(
        context_id=rows.context.context_id,
        cursor=encode_message_log_cursor(rows.position),
        observed_at=observed_at,
        items=inference_summaries(rows, reversed(admitted), redact=redact),
        unreadable=tuple(
            UnreadableRecord(kind=row.kind, key=row.key)
            for row in held
            if isinstance(row, StoredRowInvalid)
        ),
    )


class ShownInference(NamedTuple):
    """What the rows say of an Inference that a page shows beside others."""

    admission: InferenceAdmission
    display: RunDisplay
    begun: TurnFigures | None

    def summary(self, redact: Redact) -> DashboardInferenceSummaryView:
        """As a person sees it, less what `redact` takes out of a text now."""

        return _summary(self.admission, self.display, self.begun, redact)


def shown_inferences(
    rows: RowReader, admissions: Iterable[InferenceAdmission]
) -> tuple[ShownInference, ...]:
    displays = InferenceDisplays(rows)
    return tuple(
        ShownInference(admission, displays.of(admission), _first_turn(rows, admission))
        for admission in admissions
    )


def inference_summaries(
    rows: RowReader, admissions: Iterable[InferenceAdmission], *, redact: Redact
) -> tuple[DashboardInferenceSummaryView, ...]:
    """These Inferences, as a page that shows a few of them states each."""

    return tuple(shown.summary(redact) for shown in shown_inferences(rows, admissions))


def inference_detail(
    rows: ContextRows,
    *,
    inference_id: InferenceAddress,
    redact: Redact,
    observed_at: OccurredAt,
) -> DashboardInferenceDetailView:
    context_id = rows.context.context_id
    admission = addressed_inference(rows, inference_id)
    if admission is None or admission.lifecycle is None:
        raise LookupError(
            f"Inference does not exist in Context {context_id}: {inference_id}"
        )
    identity = str(admission.origin.operation_id)
    display = InferenceDisplays(rows).of(admission)
    code_runs = {
        code_run_id
        for _number, (code_run_id,) in rows.keys(CODE_RUN_RECORD, "inference", identity)
    }
    failed = {
        code_run_id
        for _number, (code_run_id,) in rows.keys(CODE_RUN_SETTLEMENT, "failed", "1")
    }
    active = {
        code_run_id
        for _number, (code_run_id,) in rows.keys(
            CODE_RUN_RECORD, *CODE_RUN_RECORD.unfinished
        )
    }
    return DashboardInferenceDetailView(
        context_id=context_id,
        inference_id=inference_public_id(admission.origin),
        cursor=encode_message_log_cursor(rows.position),
        observed_at=observed_at,
        inference=_summary(admission, display, _first_turn(rows, admission), redact),
        configuration=_configuration(
            kept_configuration(rows, admission.configuration_ref)
        ),
        naming_usage=_naming_usage(display.recorded),
        turn_count=rows.count(TURN, "inference", identity),
        code_run_count=len(code_runs),
        failed_code_run_count=len(code_runs & failed),
        active_code_run_count=len(code_runs & active),
    )


def _first_turn(rows: RowReader, admission: InferenceAdmission) -> TurnFigures | None:
    page = rows.page(
        TURN,
        RowPage(lookup=("inference", str(admission.origin.operation_id)), limit=1),
    )
    return TurnFigures.model_validate(page[0][1]) if page else None


def _summary(
    admission: InferenceAdmission,
    display: RunDisplay,
    begun: TurnFigures | None,
    redact: Redact,
) -> DashboardInferenceSummaryView:
    lifecycle = admission.lifecycle
    if lifecycle is None:
        raise ValueError("Inference has no lifecycle evidence")
    failure = lifecycle.failure
    model_failure, reason = _failure_summary(failure, redact)
    return DashboardInferenceSummaryView(
        context_id=admission.context_id,
        inference_id=inference_public_id(admission.origin),
        name=display.name,
        name_source=None
        if display.recorded is None
        else DashboardInferenceNameSource(display.recorded.source.value),
        trigger_excerpt=display.excerpt,
        maintenance=admission.maintenance or None,
        phase=DashboardInferencePhase(lifecycle.phase.value),
        admitted_at=admission.admitted_at,
        started_at=admission.released_started_at
        if admission.released_started_at is not None or begun is None
        else begun.requested_at,
        settled_at=lifecycle.settled_at,
        failure=reason,
        failure_cause=None if failure is None else _failure_cause(failure),
        failure_limit=None
        if failure is None or failure.limit is None
        else DashboardInferenceLimit(failure.limit.value),
        model_failure=model_failure,
    )


def _failure_summary(
    failure: RunFailure | None, redact: Redact
) -> tuple[DashboardModelFailureView | None, str | None]:
    if failure is None:
        return None, None

    def line(text: str) -> str:
        shown = " ".join(redact(text).split())
        if len(shown) <= _FAILURE_LINE_CHARS:
            return shown
        return shown[: _FAILURE_LINE_CHARS - 1].rstrip() + "…"

    model_failure = dashboard_model_failure(failure.model_failure, redact=line)
    if model_failure is not None:
        kind = model_failure.cause_type or model_failure.code.value
        detail = model_failure.cause or model_failure.upstream
        return model_failure, line(f"{kind}: {detail}" if detail else kind)
    summary = failure.developer.summary
    _, marker, exception = summary.partition("; error_type=")
    kind, separator, detail = exception.partition(" reason=")
    return None, line(f"{kind}: {detail}" if marker and separator else summary)


def _failure_cause(failure: RunFailure) -> DashboardInferenceFailureCause:
    """Why a failed Inference stopped, from its recorded limit and category."""

    if failure.limit is not None:
        return DashboardInferenceFailureCause.LIMIT_REACHED
    if failure.model_failure is not None:
        return DashboardInferenceFailureCause.MODEL_REQUEST_FAILED
    if failure.category is ErrorCategory.SANDBOX_FAILED:
        return DashboardInferenceFailureCause.ENVIRONMENT_FAILED
    if failure.category is ErrorCategory.WORKSPACE_FOLDER_MISSING:
        return DashboardInferenceFailureCause.WORKSPACE_FOLDER_MISSING
    return DashboardInferenceFailureCause.RUNTIME_FAULT


def _configuration(recorded: ResolvedContext) -> DashboardInferenceConfigurationView:
    return DashboardInferenceConfigurationView(
        lineage=recorded.lineage,
        settings=recorded.settings,
        setting_origins=tuple(
            DashboardInferenceSettingOriginView(
                name=item.name, scope=item.scope, origin=item.origin
            )
            for item in recorded.setting_origins
        ),
        plugins=tuple(
            DashboardInferencePluginSnapshotView(
                name=item.name, binding=item.binding, origin=item.origin
            )
            for item in recorded.plugins
        ),
        secrets=tuple(
            DashboardInferenceSecretSnapshotView(
                name=item.name,
                revision=None if item.binding is None else item.binding.revision,
                origin=item.origin,
            )
            for item in recorded.secrets
        ),
        permission_scopes=tuple(
            DashboardInferencePermissionSnapshotView(
                origin=item.origin, permissions=item.permissions
            )
            for item in recorded.permission_scopes
        ),
    )


def _naming_usage(
    recorded: RunNameRecord | None,
) -> DashboardInferenceNamingUsageView | None:
    if recorded is None or recorded.usage is None or recorded.model_id is None:
        return None
    return DashboardInferenceNamingUsageView(
        model_id=recorded.model_id,
        input_tokens=recorded.usage.input_tokens,
        cached_input_tokens=recorded.usage.cached_input_tokens,
        output_tokens=recorded.usage.output_tokens,
        total_cost=recorded.usage.total_cost,
    )


__all__ = [
    "Redact",
    "ShownInference",
    "inference_detail",
    "inference_list",
    "inference_summaries",
    "shown_inferences",
]
