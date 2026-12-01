"""Diagnostic queries keep opaque Run identities inside their Context owner."""

import sqlite3
from pathlib import Path

import pytest
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.infra.telemetry.runtime_diagnostics import SQLiteRuntimeDiagnosticStore
from perdura.primitive.identities import ContextId, RunId, StepId


def test_same_run_and_step_names_do_not_mix_context_diagnostics(tmp_path: Path) -> None:
    store = SQLiteRuntimeDiagnosticStore(
        tmp_path / "diagnostics.db", retention_max_records=10
    )
    run = RunId("same-run")
    step = StepId("same-step")
    for context in (ContextId("one"), ContextId("two")):
        store.publish(
            RuntimeDiagnosticDraft(
                context_id=context,
                run_id=run,
                step_id=step,
                severity=RuntimeDiagnosticSeverity.ERROR,
                code=RuntimeDiagnosticCode.INFERENCE_FAILED,
                occurred_at=1,
                summary=f"Failure in {context}",
            )
        )
    rows = store.list_records(context_id=ContextId("one"), run_id=run, step_id=step)
    assert tuple(row.summary for row in rows) == ("Failure in one",)
    grouped = store.list_run_records(ContextId("two"), (run,))
    assert tuple(row.summary for row in grouped[run]) == ("Failure in two",)
    store.close()


def test_a_scoped_diagnostic_query_requires_its_context(tmp_path: Path) -> None:
    store = SQLiteRuntimeDiagnosticStore(
        tmp_path / "diagnostics.db", retention_max_records=10
    )
    with pytest.raises(ValueError, match="Context"):
        store.list_records(run_id=RunId("opaque"))
    with pytest.raises(ValueError, match="Context"):
        RuntimeDiagnosticDraft(
            run_id=RunId("opaque"),
            severity=RuntimeDiagnosticSeverity.ERROR,
            code=RuntimeDiagnosticCode.INFERENCE_FAILED,
            occurred_at=1,
            summary="Failure",
        )
    store.close()


def test_unsupported_diagnostic_schema_is_refused_without_mutation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "diagnostics.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE runtime_diagnostics (diagnostic_id TEXT PRIMARY KEY)"
        )
    before = path.read_bytes()
    store = SQLiteRuntimeDiagnosticStore(path, retention_max_records=10)
    with pytest.raises(ValueError, match="unsupported schema"):
        store.list_records()
    store.close()
    assert path.read_bytes() == before
