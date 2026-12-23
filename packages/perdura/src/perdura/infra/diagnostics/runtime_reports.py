"""Read the wake and Maintenance reports from the recorded Context stores.

Each Context is read once, from its committed store, so the reports answer the
same whether or not a Host runs. A store nothing wrote to since the window
began holds no row of it and is left unread.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.infra.diagnostics.message_log_access import (
    SqliteDiagnosticsMessageLogReader,
)
from perdura.infra.persistence.context.layout import context_store_path
from perdura.kernel.context.code_run_definitions import (
    INFERENCE_ENDED,
    InferenceEnded,
)
from perdura.kernel.context.maintenance_effect import maintenance_runs
from perdura.kernel.context.wake_ledger import (
    LoggedMessage,
    WakeLedger,
    summarize_wakes,
    wake_ledger,
    wake_message_ids,
)
from perdura.primitive.identities import ContextId


def _stores(
    instance_root: Path, context_ids: tuple[ContextId, ...], since: float | None
) -> Iterator[tuple[ContextId, SqliteDiagnosticsMessageLogReader]]:
    for context_id in context_ids:
        path = context_store_path(instance_root, context_id)
        if not path.is_file():
            continue
        if since is not None:
            log = path.with_name(f"{path.name}-wal")
            written = max(
                item.stat().st_mtime for item in (path, log) if item.is_file()
            )
            if written < since:
                continue
        yield context_id, SqliteDiagnosticsMessageLogReader(path)


def wake_report(
    instance_root: Path,
    context_ids: tuple[ContextId, ...],
    *,
    since: float | None,
    limit: int,
) -> JsonObject:
    """The totals of the window and its newest `limit` rows, oldest first."""

    ledgers: list[WakeLedger] = []
    for _, store in _stores(instance_root, context_ids, since):
        state = store.read_state()
        messages = {
            message_id: LoggedMessage(record.message_name, record.data)
            for message_id, record in store.read_records(
                wake_message_ids(state)
            ).items()
        }
        ledgers.append(wake_ledger(state, messages, since=since))
    rows = sorted(
        (row for ledger in ledgers for row in ledger.rows),
        key=lambda row: float(row.admitted_at),
    )
    return validate_json_object_projection(
        {
            "summary": summarize_wakes(ledgers).model_dump(mode="json"),
            "rows": [row.model_dump(mode="json") for row in rows[-limit:]],
            "omitted_rows": max(0, len(rows) - limit),
        },
        location="wake report",
    )


def maintenance_report(
    instance_root: Path,
    context_ids: tuple[ContextId, ...],
    *,
    since: float | None,
    limit: int,
) -> JsonObject:
    """The newest `limit` Maintenances of the window, oldest first."""

    rows: list[tuple[float, dict[str, object]]] = []
    for context_id, store in _stores(instance_root, context_ids, since):
        state = store.read_state()
        settlements = tuple(
            identity
            for admission in state.code_runs.admissions
            if admission.maintenance
            and admission.lifecycle is not None
            and (identity := admission.lifecycle.terminal_message_id) is not None
        )
        effects = {
            message_id: effect
            for message_id, record in store.read_records(settlements).items()
            if record.message_name == INFERENCE_ENDED
            and (
                effect := InferenceEnded.model_validate(record.data).maintenance_effect
            )
            is not None
        }
        rows.extend(
            (
                float(run.admitted_at),
                {"context_id": str(context_id), **run.model_dump(mode="json")},
            )
            for run in maintenance_runs(state, effects, since=since)
        )
    rows.sort(key=lambda item: item[0])
    return validate_json_object_projection(
        {
            "rows": [row for _, row in rows[-limit:]],
            "omitted_rows": max(0, len(rows) - limit),
        },
        location="Maintenance report",
    )


__all__ = ["maintenance_report", "wake_report"]
