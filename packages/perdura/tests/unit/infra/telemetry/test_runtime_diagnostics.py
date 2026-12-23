from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path

import pytest
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.infra.telemetry.runtime_diagnostics import (
    ROTATED_RUNTIME_DIAGNOSTIC_FILE_NAME,
    BindableRuntimeDiagnosticSink,
    RuntimeDiagnosticFileReader,
    RuntimeDiagnosticFileStore,
    resolve_runtime_diagnostic_file_path,
)
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    OperationId,
    RunId,
)


def _diagnostic(
    index: int, *, context: str = "context-1", inference: str = "inference-1"
) -> RuntimeDiagnosticDraft:
    return RuntimeDiagnosticDraft(
        severity=RuntimeDiagnosticSeverity.WARNING,
        code=RuntimeDiagnosticCode.INFERENCE_RETRY,
        occurred_at=float(index),
        summary=f"retry-{index}",
        context_id=ContextId(context),
        inference_id=InferenceAddress(inference),
        code_run_id=f"code-run-{index}",
    )


def _path(root: Path) -> Path:
    (root / "_instance").mkdir(parents=True, exist_ok=True)
    return resolve_runtime_diagnostic_file_path(root)


@pytest.fixture
def open_store() -> Iterator[Callable[..., RuntimeDiagnosticFileStore]]:
    """Open stores the way their owners do, and close each when the test ends."""

    opened: list[RuntimeDiagnosticFileStore] = []

    def open_one(path: Path, **options) -> RuntimeDiagnosticFileStore:
        store = RuntimeDiagnosticFileStore(path, **options)
        opened.append(store)
        return store

    yield open_one
    for store in opened:
        store.close()


def test_the_file_pair_stays_within_retention_and_keeps_the_newest(
    tmp_path: Path, open_store
) -> None:
    path = _path(tmp_path)
    store = open_store(path, retention_max_records=10)

    for index in range(33):
        store.publish(_diagnostic(index))
    records = store.list_records(limit=100)

    assert 5 <= len(records) <= 10
    assert [record.summary for record in records] == [
        f"retry-{index}" for index in range(32, 32 - len(records), -1)
    ]
    rotated = path.with_name(ROTATED_RUNTIME_DIAGNOSTIC_FILE_NAME)
    lines = sum(len(file.read_text().splitlines()) for file in (path, rotated))
    assert lines <= 10
    assert RuntimeDiagnosticFileReader(path).list_records(limit=100) == records


def test_a_reopened_store_keeps_earlier_records_and_skips_a_torn_line(
    tmp_path: Path, open_store
) -> None:
    path = _path(tmp_path)
    first = open_store(path, retention_max_records=10, host_runtime_id="host-1")
    first.publish(_diagnostic(1))
    first.close()
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"severity": "warn')

    second = open_store(path, retention_max_records=10, host_runtime_id="host-2")
    second.publish(_diagnostic(2))

    assert [
        (record.summary, record.host_runtime_id) for record in second.list_records()
    ] == [("retry-2", "host-2"), ("retry-1", "host-1")]


def test_filters_keep_opaque_identities_inside_their_context(
    tmp_path: Path, open_store
) -> None:
    store = open_store(_path(tmp_path), retention_max_records=20)
    same = InferenceAddress("same")
    store.publish(_diagnostic(1, context="one", inference="same"))
    store.publish(_diagnostic(2, context="two", inference="same"))

    rows = store.list_records(context_id=ContextId("one"), inference_id=same)
    assert [row.summary for row in rows] == ["retry-1"]
    grouped = store.list_inference_records(ContextId("two"), (same,))
    assert [row.summary for row in grouped[same]] == ["retry-2"]
    with pytest.raises(ValueError, match="Context"):
        store.list_records(inference_id=same)
    with pytest.raises(ValueError, match="Context"):
        RuntimeDiagnosticDraft(
            inference_id=same,
            severity=RuntimeDiagnosticSeverity.ERROR,
            code=RuntimeDiagnosticCode.INFERENCE_FAILED,
            occurred_at=1,
            summary="Failure",
        )


def test_bindable_sink_drains_startup_diagnostics_once(
    tmp_path: Path, open_store
) -> None:
    sink = BindableRuntimeDiagnosticSink()
    sink.publish(_diagnostic(1))
    store = open_store(_path(tmp_path), retention_max_records=10)

    sink.bind(store)
    sink.publish(_diagnostic(2))

    assert [record.summary for record in store.list_records()] == [
        "retry-2",
        "retry-1",
    ]


def test_storage_failure_is_observation_only(tmp_path: Path, open_store) -> None:
    path = _path(tmp_path)
    path.mkdir(parents=True)
    store = open_store(path, retention_max_records=10)

    store.publish(_diagnostic(2))
    store.flush()

    assert path.is_dir()


def test_a_first_publish_after_its_root_is_removed_does_not_recreate_it(
    tmp_path: Path, open_store
) -> None:
    root = tmp_path / "instance"
    store = open_store(
        resolve_runtime_diagnostic_file_path(root), retention_max_records=10
    )

    store.publish(_diagnostic(1))
    store.flush()

    assert not root.exists()


def test_the_latest_inference_record_is_one_of_the_running_host(
    tmp_path: Path,
) -> None:
    """A retry an earlier Host run waited on ended with that Host."""

    native = _diagnostic(1).model_copy(
        update={"operation_id": OperationId("inference-1"), "attempt": 2}
    )
    found: list[bool] = []
    for at, host, publishes in (
        (1.0, "host-1", True),
        (2.0, "host-2", False),
        (3.0, "host-2", True),
    ):
        with closing(
            RuntimeDiagnosticFileStore(
                _path(tmp_path), retention_max_records=10, host_runtime_id=host
            )
        ) as store:
            sink = BindableRuntimeDiagnosticSink()
            sink.bind(store, latest=store)
            if publishes:
                sink.publish(native.model_copy(update={"occurred_at": at}))
                sink.publish(
                    native.model_copy(
                        update={
                            "occurred_at": at + 0.1,
                            "context_id": ContextId("foreign-owner"),
                        }
                    )
                )
            record = sink.latest_native_inference_record(
                ContextId("context-1"), OperationId("inference-1")
            )
            found.append(record is not None)
            if record is not None:
                assert (record.occurred_at, record.attempt) == (at, 2)
                assert (
                    sink.latest_inference_record(
                        ContextId("context-1"), RunId("inference-1")
                    )
                    == record
                )
                assert store.list_operation_records(
                    ContextId("context-1"), (OperationId("inference-1"),), limit=1
                ) == {OperationId("inference-1"): (record,)}
    assert found == [True, False, True]
