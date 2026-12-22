from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path

import pytest
from helpers.sqlite_transaction import sqlite_transaction
from helpers.sqlite_work import install_sqlite_work_meter
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.infra.telemetry.runtime_diagnostics import (
    BindableRuntimeDiagnosticSink,
    SQLiteRuntimeDiagnosticStore,
)
from perdura.primitive.identities import ContextId, OperationId, RunId, StepId

# Historical Task-scoped schemas remain as rejection fixtures. The accepted
# native storage contract does not migrate or alias them into Context/Run rows.
_PRE_FIX_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runtime_diagnostics (
    diagnostic_id TEXT PRIMARY KEY,
    severity      TEXT NOT NULL,
    code          TEXT NOT NULL,
    occurred_at   REAL NOT NULL,
    summary       TEXT NOT NULL,
    task_id       TEXT,
    step_id       TEXT,
    operation_id  TEXT,
    trace_id      TEXT,
    inserted_at   REAL NOT NULL
);
"""

_PRE_FIX_INSERT_SQL = """
INSERT INTO runtime_diagnostics (
    diagnostic_id, severity, code, occurred_at, summary, task_id,
    step_id, operation_id, trace_id, inserted_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

# The exact pre-classification schema/insert shape (RUNTIME-DIAG-STORE
# -SCENARIO-004/005), frozen the same way as `_PRE_FIX_SCHEMA_SQL`: this is
# the real shape a store had once the retry columns landed but before
# provider_category/provider_code/cause_type did.
_PRE_CLASSIFICATION_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runtime_diagnostics (
    diagnostic_id TEXT PRIMARY KEY,
    severity      TEXT NOT NULL,
    code          TEXT NOT NULL,
    occurred_at   REAL NOT NULL,
    summary       TEXT NOT NULL,
    task_id       TEXT,
    step_id       TEXT,
    operation_id  TEXT,
    trace_id      TEXT,
    inserted_at   REAL NOT NULL,
    attempt       INTEGER,
    provider      TEXT,
    delay_ms      REAL
);
"""

_PRE_CLASSIFICATION_INSERT_SQL = """
INSERT INTO runtime_diagnostics (
    diagnostic_id, severity, code, occurred_at, summary, task_id,
    step_id, operation_id, trace_id, inserted_at, attempt, provider, delay_ms
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _diagnostic(index: int) -> RuntimeDiagnosticDraft:
    return RuntimeDiagnosticDraft(
        severity=RuntimeDiagnosticSeverity.WARNING,
        code=RuntimeDiagnosticCode.NAMESPACE_GENERATION_WRITE_FAILED,
        occurred_at=float(index),
        summary=f"checkpoint-{index}",
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        step_id=StepId(f"step-{index}"),
    )


@pytest.fixture
def open_store() -> Iterator[Callable[..., SQLiteRuntimeDiagnosticStore]]:
    """Open stores the way their owners do, and close each when the test ends."""

    opened: list[SQLiteRuntimeDiagnosticStore] = []

    def open_one(
        db_path: Path, *, retention_max_records: int
    ) -> SQLiteRuntimeDiagnosticStore:
        store = SQLiteRuntimeDiagnosticStore(
            db_path, retention_max_records=retention_max_records
        )
        opened.append(store)
        return store

    yield open_one
    for store in opened:
        store.close()


def test_store_filters_typed_diagnostics_and_prunes_oldest(
    tmp_path, open_store
) -> None:
    store = open_store(
        tmp_path / "runtime-diagnostics.db",
        retention_max_records=2,
    )

    store.publish(_diagnostic(1))
    store.publish(_diagnostic(2))
    store.publish(_diagnostic(3))

    records = store.list_records(
        context_id=ContextId("context-1"), run_id=RunId("run-1")
    )
    assert [record.summary for record in records] == ["checkpoint-3", "checkpoint-2"]
    assert (
        store.list_records(context_id=ContextId("context-1"), step_id=StepId("step-1"))
        == ()
    )


def test_bindable_sink_drains_startup_diagnostics_once(tmp_path, open_store) -> None:
    sink = BindableRuntimeDiagnosticSink()
    sink.publish(_diagnostic(1))
    store = open_store(
        tmp_path / "runtime-diagnostics.db",
        retention_max_records=10,
    )

    sink.bind(store)
    sink.publish(_diagnostic(2))

    assert [record.summary for record in store.list_records()] == [
        "checkpoint-2",
        "checkpoint-1",
    ]


def test_storage_failure_is_observation_only(tmp_path, open_store) -> None:
    invalid_database_path = tmp_path / "database-directory"
    invalid_database_path.mkdir()
    store = open_store(
        invalid_database_path,
        retention_max_records=10,
    )

    store.publish(_diagnostic(2))

    assert invalid_database_path.is_dir()


def test_a_first_publish_after_its_root_is_removed_does_not_recreate_it(
    tmp_path,
) -> None:
    root = tmp_path / "instance"
    root.mkdir()
    store = SQLiteRuntimeDiagnosticStore(
        root / "runtime-diagnostics.db",
        retention_max_records=10,
        # The removal is not yet observed: the guard still admits the open.
        storage_guard=lambda: None,
    )
    root.rmdir()
    try:
        store.publish(_diagnostic(1))
    finally:
        store.close()

    assert not root.exists()


def test_store_round_trips_retry_diagnostic_fields(tmp_path, open_store) -> None:
    """RUNTIME-DIAG-STORE-SCENARIO-001: attempt/provider/delay_ms survive the
    real SQLite round-trip instead of silently reading back as None."""

    store = open_store(
        tmp_path / "runtime-diagnostics.db",
        retention_max_records=10,
    )

    store.publish(
        RuntimeDiagnosticDraft(
            severity=RuntimeDiagnosticSeverity.WARNING,
            code=RuntimeDiagnosticCode.INFERENCE_RETRY,
            occurred_at=1.0,
            summary="empty_completion: retrying attempt=2/3",
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            step_id=StepId("step-1"),
            attempt=2,
            provider="anthropic",
            delay_ms=1500.0,
        )
    )

    (record,) = store.list_records(
        context_id=ContextId("context-1"), run_id=RunId("run-1")
    )
    assert record.attempt == 2
    assert record.provider == "anthropic"
    assert record.delay_ms == 1500.0


@pytest.mark.parametrize(
    ("schema_sql", "insert_sql", "values"),
    [
        pytest.param(
            _PRE_FIX_SCHEMA_SQL,
            _PRE_FIX_INSERT_SQL,
            (
                "diagnostic-legacy",
                RuntimeDiagnosticSeverity.WARNING.value,
                RuntimeDiagnosticCode.INFERENCE_RETRY.value,
                1.0,
                "empty_completion: retrying attempt=1/3",
                "legacy-task",
                "step-1",
                None,
                None,
                1.0,
            ),
            id="before-retry-fields",
        ),
        pytest.param(
            _PRE_CLASSIFICATION_SCHEMA_SQL,
            _PRE_CLASSIFICATION_INSERT_SQL,
            (
                "diagnostic-legacy",
                RuntimeDiagnosticSeverity.ERROR.value,
                RuntimeDiagnosticCode.INFERENCE_RETRY_EXHAUSTED.value,
                1.0,
                "timeout: retry budget exhausted after 3 attempt(s)",
                "legacy-task",
                "step-1",
                None,
                None,
                1.0,
                3,
                "anthropic",
                None,
            ),
            id="before-classification-fields",
        ),
    ],
)
def test_store_rejects_legacy_task_schema_without_migration(
    tmp_path, open_store, schema_sql, insert_sql, values
) -> None:
    db_path = tmp_path / "runtime-diagnostics.db"
    with sqlite_transaction(db_path) as connection:
        connection.executescript(schema_sql)
        connection.execute(insert_sql, values)

    store = open_store(db_path, retention_max_records=10)
    with pytest.raises(ValueError, match="unsupported schema"):
        store.list_records()

    with sqlite_transaction(db_path) as connection:
        columns = tuple(
            str(row[1])
            for row in connection.execute("PRAGMA table_info(runtime_diagnostics)")
        )
        rows = int(
            connection.execute("SELECT COUNT(*) FROM runtime_diagnostics").fetchone()[0]
        )
    assert "task_id" in columns
    assert rows == 1


def test_store_round_trips_classification_fields(tmp_path, open_store) -> None:
    """RUNTIME-DIAG-STORE-SCENARIO-004: provider_category/provider_code/
    cause_type survive the real SQLite round-trip instead of silently
    reading back as None -- the exact defect a manual `perdura run` repro
    against a scripted non-retryable failure surfaced before this fix."""

    store = open_store(
        tmp_path / "runtime-diagnostics.db",
        retention_max_records=10,
    )

    store.publish(
        RuntimeDiagnosticDraft(
            severity=RuntimeDiagnosticSeverity.ERROR,
            code=RuntimeDiagnosticCode.INFERENCE_FAILED,
            occurred_at=1.0,
            summary="invalid_configuration: inference failed model='fake-model'",
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            step_id=StepId("step-1"),
            provider_category="configuration",
            provider_code="invalid_configuration",
            cause_type="litellm.exceptions.BadRequestError",
        )
    )

    (record,) = store.list_records(
        context_id=ContextId("context-1"), run_id=RunId("run-1")
    )
    assert record.provider_category == "configuration"
    assert record.provider_code == "invalid_configuration"
    assert record.cause_type == "litellm.exceptions.BadRequestError"


def _run_diagnostic(index: int, run: str) -> RuntimeDiagnosticDraft:
    return RuntimeDiagnosticDraft(
        severity=RuntimeDiagnosticSeverity.WARNING,
        code=RuntimeDiagnosticCode.INFERENCE_RETRY,
        occurred_at=float(index),
        summary=f"retry-{index}",
        context_id=ContextId("context"),
        run_id=RunId(run),
        step_id=StepId(f"{run}-step"),
    )


def test_a_diagnostic_costs_one_record_not_the_retained_store(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OSW-A-DIAGNOSTIC-COSTS-ONE-RECORD: publishing one diagnostic into a
    full store, and reading one Run's records, do the same SQLite work at 10
    and at 1,000 retained records, and the store keeps the newest ones."""

    publish_steps: dict[int, int] = {}
    read_steps: dict[int, int] = {}
    for retained in (10, 1000):
        meter = install_sqlite_work_meter(monkeypatch)
        store = SQLiteRuntimeDiagnosticStore(
            tmp_path / f"diagnostics-{retained}.db", retention_max_records=retained
        )
        for index in range(retained):
            store.publish(_run_diagnostic(index, "other"))
        store.publish(_run_diagnostic(retained, "mine"))

        publish_steps[retained] = meter.measure(
            lambda retained=retained, store=store: store.publish(
                _run_diagnostic(retained + 1, "mine")
            )
        )
        meter.reset()
        mine = store.list_records(context_id=ContextId("context"), run_id=RunId("mine"))
        read_steps[retained] = meter.steps
        by_step = store.list_records(
            context_id=ContextId("context"), step_id=StepId("mine-step")
        )

        assert [record.summary for record in mine] == [
            f"retry-{retained + 1}",
            f"retry-{retained}",
        ]
        assert by_step == mine
        every = store.list_records(limit=retained + 10)
        assert len(every) == retained
        assert every[-1].summary == "retry-2"
        store.close()

    assert publish_steps[1000] <= publish_steps[10] + 200, publish_steps
    assert read_steps[1000] <= read_steps[10] + 200, read_steps


_BEFORE_HOST_RUN_SCHEMA_SQL = """
CREATE TABLE runtime_diagnostics (
    diagnostic_id TEXT PRIMARY KEY,
    severity      TEXT NOT NULL,
    code          TEXT NOT NULL,
    occurred_at   REAL NOT NULL,
    summary       TEXT NOT NULL,
    context_id   TEXT,
    run_id       TEXT,
    step_id       TEXT,
    operation_id  TEXT,
    trace_id      TEXT,
    inserted_at   REAL NOT NULL,
    attempt       INTEGER,
    provider      TEXT,
    delay_ms      REAL,
    provider_category TEXT,
    provider_code     TEXT,
    cause_type        TEXT
);
INSERT INTO runtime_diagnostics (
    diagnostic_id, severity, code, occurred_at, summary, inserted_at
) VALUES ('earlier', 'error', 'host.heartbeat_overdue', 1.0, 'missed', 1.0);
"""


def test_a_host_store_names_its_run_and_keeps_earlier_records(tmp_path) -> None:
    db_path = tmp_path / "runtime-diagnostics.db"
    with sqlite_transaction(db_path) as connection:
        connection.executescript(_BEFORE_HOST_RUN_SCHEMA_SQL)

    reader = SQLiteRuntimeDiagnosticStore(
        db_path, retention_max_records=10, read_only=True
    )
    try:
        (earlier,) = reader.list_records()
    finally:
        reader.close()
    assert earlier.host_runtime_id is None

    writer = SQLiteRuntimeDiagnosticStore(
        db_path, retention_max_records=10, host_runtime_id="application-current"
    )
    try:
        writer.publish(
            RuntimeDiagnosticDraft(
                severity=RuntimeDiagnosticSeverity.ERROR,
                code=RuntimeDiagnosticCode.HOST_HEARTBEAT_OVERDUE,
                occurred_at=2.0,
                summary="missed again",
            )
        )
        records = writer.list_records()
    finally:
        writer.close()
    assert [(record.occurred_at, record.host_runtime_id) for record in records] == [
        (2.0, "application-current"),
        (1.0, None),
    ]


def test_the_latest_inference_record_is_one_of_the_running_host(tmp_path: Path) -> None:
    """A retry an earlier Host run waited on ended with that Host."""

    retry = RuntimeDiagnosticDraft(
        severity=RuntimeDiagnosticSeverity.WARNING,
        code=RuntimeDiagnosticCode.INFERENCE_RETRY,
        occurred_at=1.0,
        summary="retrying",
        attempt=1,
        delay_ms=50_000.0,
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
    )
    native_retry = retry.model_copy(
        update={"run_id": None, "operation_id": OperationId("inference-1")}
    )
    latest: list[bool] = []
    latest_native: list[bool] = []
    for at, host, publishes in (
        (1.0, "host-1", True),
        (2.0, "host-2", False),
        (3.0, "host-2", True),
    ):
        with closing(
            SQLiteRuntimeDiagnosticStore(
                tmp_path / "runtime-diagnostics.db",
                retention_max_records=10,
                host_runtime_id=host,
            )
        ) as store:
            sink = BindableRuntimeDiagnosticSink()
            sink.bind(store, reads=store)
            if publishes:
                sink.publish(retry.model_copy(update={"occurred_at": at}))
                sink.publish(native_retry.model_copy(update={"occurred_at": at}))
                sink.publish(
                    native_retry.model_copy(
                        update={
                            "occurred_at": at + 0.1,
                            "context_id": ContextId("foreign-owner"),
                        }
                    )
                )
            native_record = sink.latest_native_inference_record(
                ContextId("context-1"), OperationId("inference-1")
            )
            latest_native.append(native_record is not None)
            if native_record is not None:
                assert native_record.run_id is None
                assert native_record.operation_id == OperationId("inference-1")
                assert native_record.occurred_at == at
                assert store.list_operation_records(
                    ContextId("context-1"), (OperationId("inference-1"),), limit=1
                ) == {OperationId("inference-1"): (native_record,)}
            record = sink.latest_inference_record(
                ContextId("context-1"), RunId("run-1")
            )
            latest.append(record is not None)
    assert latest == [True, False, True]
    assert latest_native == [True, False, True]
