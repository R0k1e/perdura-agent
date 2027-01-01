"""Read the wake and Maintenance reports from the recorded Context stores.

Each Context is read once, from its committed store, so the reports answer the
same whether or not a Host runs. A store nothing wrote to since the window
began holds no row of it and is left unread.
"""

from __future__ import annotations

import sqlite3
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
from perdura.kernel.context.maintenance_report import (
    maintenance_runs,
    maintenance_settlements,
)
from perdura.kernel.context.request_rows import recorded_requests
from perdura.kernel.context.wake_ledger import (
    LoggedMessage,
    WakeLedger,
    summarize_wakes,
    wake_ledger,
    wake_message_ids,
)
from perdura.kernel.messaging.message_log import MessageLogError
from perdura.primitive.identities import ContextId

_UNREADABLE_STORE_ERRORS = (OSError, sqlite3.Error, MessageLogError, ValueError)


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
    unavailable: list[str] = []
    for context_id, store in _stores(instance_root, context_ids, since):
        try:
            ledger = store.read_beside_messages(
                wake_message_ids,
                lambda rows, logged: wake_ledger(
                    rows,
                    {
                        message_id: LoggedMessage(record.message_name, record.data)
                        for message_id, record in logged.items()
                    },
                    recorded_requests(rows),
                    since=since,
                ),
            )
        except _UNREADABLE_STORE_ERRORS:
            unavailable.append(str(context_id))
            continue
        ledgers.append(ledger)
    rows = sorted(
        (row for ledger in ledgers for row in ledger.rows),
        key=lambda row: float(row.admitted_at),
    )
    return validate_json_object_projection(
        {
            "summary": summarize_wakes(ledgers).model_dump(mode="json"),
            "rows": [row.model_dump(mode="json") for row in rows[-limit:]],
            "omitted_rows": max(0, len(rows) - limit),
            "unavailable_context_ids": unavailable,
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
    unavailable: list[str] = []
    for context_id, store in _stores(instance_root, context_ids, since):
        try:
            runs = store.read_beside_messages(
                maintenance_settlements,
                lambda held, logged: maintenance_runs(
                    held,
                    {
                        message_id: effect
                        for message_id, record in logged.items()
                        if record.message_name == INFERENCE_ENDED
                        and (
                            effect := InferenceEnded.model_validate(
                                record.data
                            ).maintenance_effect
                        )
                        is not None
                    },
                    since=since,
                ),
            )
        except _UNREADABLE_STORE_ERRORS:
            unavailable.append(str(context_id))
            continue
        rows.extend(
            (
                float(run.admitted_at),
                {"context_id": str(context_id), **run.model_dump(mode="json")},
            )
            for run in runs
        )
    rows.sort(key=lambda item: item[0])
    return validate_json_object_projection(
        {
            "rows": [row for _, row in rows[-limit:]],
            "omitted_rows": max(0, len(rows) - limit),
            "unavailable_context_ids": unavailable,
        },
        location="Maintenance report",
    )


__all__ = ["maintenance_report", "wake_report"]
