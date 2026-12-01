import json
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.python_value import (
    HandleIdentityField,
    HandleResultRef,
    PythonValueRef,
)
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_store_root,
    folded_stdout_path,
)
from perdura.infra.runtime.execution.python_result import admit_python_result
from perdura.infra.runtime.execution.step_text_output import (
    build_step_text_output,
    folded_stdout_agent_place,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
    context_python_values_root,
    python_value_dir,
    python_value_payload_path,
)
from perdura.infra.runtime.sandbox.python_value import materialize_python_value
from perdura.kernel.execution.python_value import (
    PythonValueCorrupt,
    PythonValueIdentityConflict,
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
    PythonValueUnavailable,
)
from perdura.plugins.builtin.shell.driver import ShellInvocationHandle
from perdura.primitive.identities import (
    ContextId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from perdura.primitive.text import (
    OBSERVATION_TEXT_CHAR_LIMIT,
    RecoveryKind,
    read_omission,
)
from pydantic import BaseModel, ConfigDict


class _Order(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    symbol: str
    usd: int


def _producer() -> PythonValueProducer:
    return PythonValueProducer(
        kind=PythonValueProducerKind.OPERATION,
        producer_id=OperationId("operation-task-create"),
    )


@pytest.mark.parametrize("same_content", [True, False])
def test_concurrent_value_publication_resolves_one_immutable_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    same_content: bool,
) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    barrier = Barrier(2)
    original_replace = os.replace

    def overlap_publications(source: Path, target: Path) -> None:
        barrier.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        original_replace(source, target)

    monkeypatch.setattr(os, "replace", overlap_publications)
    bodies = ("first", "first" if same_content else "second")
    with ThreadPoolExecutor(max_workers=2) as executor:
        writers = tuple(
            executor.submit(
                repository.write_text,
                body,
                producer=_producer(),
                slot=PythonValueSlot.CONTEXT_ARGUMENTS,
                created_at=OccurredAt(1_753_776_000.0),
            )
            for body in bodies
        )
        failures = tuple(
            writer.exception(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
            for writer in writers
        )

    if same_content:
        assert failures == (None, None)
        assert writers[0].result() == writers[1].result()
    else:
        assert sum(failure is None for failure in failures) == 1
        assert all(
            isinstance(failure, PythonValueIdentityConflict)
            for failure in failures
            if failure is not None
        )
    successful = next(
        writer.result() for writer in writers if writer.exception() is None
    )
    assert repository.read_text(successful) in bodies


def test_python_value_repository_persists_one_immutable_value_graph(
    tmp_path: Path,
) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    order = _Order(symbol="BTC", usd=59_900)

    reference = repository.write(
        order,
        producer=_producer(),
        slot=PythonValueSlot.CONTEXT_ARGUMENTS,
        created_at=OccurredAt(1_753_776_000.0),
    )
    repeated_reference = repository.write(
        order,
        producer=_producer(),
        slot=PythonValueSlot.CONTEXT_ARGUMENTS,
        created_at=OccurredAt(1_753_776_000.0),
    )

    assert repeated_reference == reference
    assert (
        materialize_python_value(
            FilesystemPythonValueRepository(tmp_path).read(reference)
        )
        == order
    )


def test_python_value_repository_rejects_a_second_value_for_one_identity(
    tmp_path: Path,
) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    repository.write(
        _Order(symbol="BTC", usd=59_900),
        producer=_producer(),
        slot=PythonValueSlot.CONTEXT_ARGUMENTS,
        created_at=OccurredAt(1_753_776_000.0),
    )

    with pytest.raises(
        PythonValueIdentityConflict,
    ):
        repository.write(
            _Order(symbol="ETH", usd=2_900),
            producer=_producer(),
            slot=PythonValueSlot.CONTEXT_ARGUMENTS,
            created_at=OccurredAt(1_753_776_000.0),
        )


def test_python_value_repository_refuses_corrupt_referenced_payload(
    tmp_path: Path,
) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    reference = repository.write(
        _Order(symbol="BTC", usd=59_900),
        producer=_producer(),
        slot=PythonValueSlot.CONTEXT_ARGUMENTS,
        created_at=OccurredAt(1_753_776_000.0),
    )
    payload_path = python_value_payload_path(tmp_path, reference)
    payload = payload_path.read_bytes()
    payload_path.write_bytes(bytes((payload[0] ^ 1,)) + payload[1:])

    with pytest.raises(PythonValueCorrupt, match="payload checksum mismatch"):
        materialize_python_value(
            FilesystemPythonValueRepository(tmp_path).read(reference)
        )


def test_python_value_repository_prunes_only_unreferenced_value_graphs(
    tmp_path: Path,
) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    retained = repository.write(
        _Order(symbol="BTC", usd=59_900),
        producer=_producer(),
        slot=PythonValueSlot.CONTEXT_ARGUMENTS,
        created_at=OccurredAt(1_753_776_000.0),
    )
    orphan = repository.write(
        _Order(symbol="ETH", usd=2_900),
        producer=_producer(),
        slot=PythonValueSlot.CODE_ARGUMENTS,
        created_at=OccurredAt(1_753_776_001.0),
    )

    removed = repository.prune(frozenset({retained}))

    assert removed == (orphan.python_value_id,)
    assert materialize_python_value(repository.read(retained)) == _Order(
        symbol="BTC", usd=59_900
    )
    assert not python_value_dir(tmp_path, orphan).exists()


def test_python_value_repository_pruning_preserves_a_corrupt_retained_graph(
    tmp_path: Path,
) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    retained = repository.write(
        _Order(symbol="BTC", usd=59_900),
        producer=_producer(),
        slot=PythonValueSlot.CONTEXT_ARGUMENTS,
        created_at=OccurredAt(1_753_776_000.0),
    )
    payload_path = python_value_payload_path(tmp_path, retained)
    payload = payload_path.read_bytes()
    payload_path.write_bytes(bytes((payload[0] ^ 1,)) + payload[1:])

    assert repository.prune(frozenset({retained})) == ()
    with pytest.raises(PythonValueCorrupt, match="payload checksum mismatch"):
        materialize_python_value(repository.read(retained))


def test_a_read_names_missing_and_corrupt_retained_graphs(
    tmp_path: Path,
) -> None:
    """PVB-002: the integrity read refuses a corrupt or missing graph."""

    repository = FilesystemPythonValueRepository(tmp_path)
    readable = repository.write(
        _Order(symbol="BTC", usd=59_900),
        producer=_producer(),
        slot=PythonValueSlot.CONTEXT_ARGUMENTS,
        created_at=OccurredAt(1_753_776_000.0),
    )
    corrupt = repository.write(
        _Order(symbol="ETH", usd=2_900),
        producer=_producer(),
        slot=PythonValueSlot.CODE_ARGUMENTS,
        created_at=OccurredAt(1_753_776_001.0),
    )
    missing = repository.write(
        _Order(symbol="SOL", usd=140),
        producer=_producer(),
        slot=PythonValueSlot.CONTEXT_RETURN_VALUE,
        created_at=OccurredAt(1_753_776_002.0),
    )
    payload_path = python_value_payload_path(tmp_path, corrupt)
    payload = payload_path.read_bytes()
    payload_path.write_bytes(bytes((payload[0] ^ 1,)) + payload[1:])
    python_value_dir(tmp_path, missing).joinpath("value-graph.cloudpickle").unlink()

    assert materialize_python_value(repository.read(readable)) == _Order(
        symbol="BTC", usd=59_900
    )
    with pytest.raises(PythonValueCorrupt):
        materialize_python_value(repository.read(corrupt))
    with pytest.raises(PythonValueUnavailable):
        materialize_python_value(repository.read(missing))


def test_python_result_admission_stores_only_a_resource_handle_identity(
    tmp_path: Path,
) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    handle = ShellInvocationHandle(
        operation_id=OperationId("handle:shell:job-1:inv-1"),
        invocation_id="inv-1",
        command=("echo", "ok"),
        session_id="session-1",
    )

    reference = admit_python_result(
        HandleResultRef(
            handle_type=type(handle).__name__,
            identity=tuple(
                HandleIdentityField(name=name, value=value)
                for name, value in handle.identity_data().items()
            ),
        ),
        repository=repository,
        producer=_producer(),
        slot=PythonValueSlot.CONTEXT_RETURN_VALUE,
        created_at=OccurredAt(1_753_776_000.0),
        owner_context_id=ContextId("returned-context"),
        owner_run_id=RunId("returned-run"),
    )

    assert reference == HandleResultRef(
        handle_type="ShellInvocationHandle",
        identity=(
            HandleIdentityField(
                name="operation_id",
                value="handle:shell:job-1:inv-1",
            ),
            HandleIdentityField(name="invocation_id", value="inv-1"),
            HandleIdentityField(name="session_id", value="session-1"),
            HandleIdentityField(name="execution_kind", value="persistent_session"),
            HandleIdentityField(name="execution_boundary", value="task_sandbox"),
        ),
        owner_context_id=ContextId("returned-context"),
        owner_run_id=RunId("returned-run"),
    )
    assert not context_python_values_root(tmp_path).exists()


def _omission_of(display: str):
    for line in display.splitlines():
        parsed = read_omission(line)
        if parsed is not None:
            return parsed
    raise AssertionError("display held no omission mark")


def _step_producer() -> PythonValueProducer:
    return PythonValueProducer(
        kind=PythonValueProducerKind.STEP,
        producer_id=StepId("step-text-body"),
    )


def test_the_repository_publishes_a_text_body_under_the_same_lifecycle(
    tmp_path: Path,
) -> None:
    """LARGE-VALUE-001/004 (a-large-durable-value-is-stored-once).

    A durable text body shares this store's root, identity derivation, manifest
    and prune, and differs only in its encoding. That is why it lives here
    rather than in a sibling store: a second prune could disagree with this one
    about what is still reachable, and nothing would notice.
    """

    repository = FilesystemPythonValueRepository(tmp_path)
    body = "line one\nline two\n" * 4096

    reference = repository.write_text(
        body,
        producer=_step_producer(),
        slot=PythonValueSlot.STEP_TEXT_OUTPUT,
        created_at=OccurredAt(1_753_776_000.0),
    )

    assert repository.read_text(reference) == body
    manifest = json.loads(
        (python_value_dir(tmp_path, reference) / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert manifest["encoding"] == "utf8_text"
    assert manifest["byte_size"] == len(body.encode("utf-8"))
    assert python_value_dir(tmp_path, reference).is_relative_to(
        context_python_values_root(tmp_path)
    )


def test_reading_a_text_body_as_a_value_graph_is_refused_by_encoding(
    tmp_path: Path,
) -> None:
    """Each read states which encoding it expects.

    The two encodings share one store, so a caller that asks for the wrong one
    is told which object it found rather than handed a cloudpickle decode
    failure whose message names neither encoding.
    """

    repository = FilesystemPythonValueRepository(tmp_path)
    reference = repository.write_text(
        "a durable body",
        producer=_step_producer(),
        slot=PythonValueSlot.STEP_TEXT_OUTPUT,
        created_at=OccurredAt(1_753_776_000.0),
    )

    with pytest.raises(PythonValueCorrupt) as captured:
        materialize_python_value(repository.read(reference))

    assert "utf8_text" in str(captured.value)


def test_a_step_output_over_the_display_bound_publishes_its_whole_body(
    tmp_path: Path,
) -> None:
    """LARGE-VALUE-001/002 (a-large-durable-value-is-stored-once).

    The property that keeps a Step's record from following its output's size,
    stated where the rendering happens. Two sources three orders of magnitude
    apart produce displays differing only by the decimal digits of the omitted
    count the marker spells, and each one's whole output is still readable from
    the store.
    """

    repository = FilesystemPythonValueRepository(tmp_path)
    private_root = context_shared_root(tmp_path, ContextId("context"))
    limit = OBSERVATION_TEXT_CHAR_LIMIT
    smaller_source = "x" * (limit * 2)
    larger_source = "y" * (limit * 2000)

    smaller = build_step_text_output(
        smaller_source,
        producer=_step_producer(),
        repository=repository,
        created_at=OccurredAt(1_753_776_000.0),
        private_root=private_root,
        step_index=0,
    )
    larger = build_step_text_output(
        larger_source,
        producer=PythonValueProducer(
            kind=PythonValueProducerKind.STEP,
            producer_id=PythonValueProducerId("step-larger"),
        ),
        repository=repository,
        created_at=OccurredAt(1_753_776_000.0),
        private_root=private_root,
        step_index=1,
    )

    display_growth = len(larger.display) - len(smaller.display)
    assert display_growth == len(str(len(larger_source) - limit)) - len(
        str(len(smaller_source) - limit)
    )
    assert smaller.body_ref is not None
    assert larger.body_ref is not None
    assert repository.read_text(smaller.body_ref) == smaller_source
    assert repository.read_text(larger.body_ref) == larger_source
    assert (
        folded_stdout_path(private_root, 0).read_text(encoding="utf-8")
        == smaller_source
    )
    assert (
        folded_stdout_path(private_root, 1).read_text(encoding="utf-8") == larger_source
    )
    smaller_omission = _omission_of(smaller.display)
    larger_omission = _omission_of(larger.display)
    assert smaller_omission.recovery is RecoveryKind.PLACE
    assert larger_omission.recovery is RecoveryKind.PLACE
    assert smaller_omission.target == folded_stdout_agent_place(0)
    assert larger_omission.target == folded_stdout_agent_place(1)


def test_a_step_output_within_the_display_bound_publishes_nothing(
    tmp_path: Path,
) -> None:
    """A body exists exactly when the display omitted something.

    Stated as the relation the model's own validator enforces, so a short Step
    pays for no store object and a reader can tell from the record alone
    whether there is more to fetch.
    """

    repository = FilesystemPythonValueRepository(tmp_path)
    private_root = context_shared_root(tmp_path, ContextId("context"))
    source = "the whole output\n"

    output = build_step_text_output(
        source,
        producer=_step_producer(),
        repository=repository,
        created_at=OccurredAt(1_753_776_000.0),
        private_root=private_root,
        step_index=0,
    )

    assert output.display == source
    assert output.total_characters == len(source)
    assert output.omitted_characters == 0
    assert output.body_ref is None
    assert not folded_stdout_path(private_root, 0).exists()


def test_a_content_hash_long_text_body_is_idempotent_for_matching_bytes(
    tmp_path: Path,
) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    body = "line one\nline two\n" * 4096
    producer = PythonValueProducer(
        kind=PythonValueProducerKind.TEXT_CONTENT,
        producer_id=PythonValueProducerId(sha256(body.encode("utf-8")).hexdigest()),
    )

    first = repository.write_text(
        body,
        producer=producer,
        slot=PythonValueSlot.LONG_TEXT,
        created_at=OccurredAt(1.0),
    )
    second = repository.write_text(
        body,
        producer=producer,
        slot=PythonValueSlot.LONG_TEXT,
        created_at=OccurredAt(2.0),
    )

    assert first == second
    assert repository.read_text(first) == body
    manifest = json.loads(
        (python_value_dir(tmp_path, first) / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert manifest["encoding"] == "utf8_text"
    assert manifest["slot"] == PythonValueSlot.LONG_TEXT.value
    assert manifest["producer"]["kind"] == PythonValueProducerKind.TEXT_CONTENT.value
    assert python_value_dir(tmp_path, first).is_relative_to(
        context_python_values_root(tmp_path)
    )


def test_folded_stdout_remains_private_to_its_exact_context(tmp_path: Path) -> None:
    owners = (
        (ContextId("context"), RunId("run")),
        (ContextId("other-context"), RunId("run")),
    )
    contents = (
        "first" * OBSERVATION_TEXT_CHAR_LIMIT,
        "second" * OBSERVATION_TEXT_CHAR_LIMIT,
    )
    paths = []
    for (context_id, run_id), content in zip(owners, contents, strict=True):
        private_root = context_shared_root(tmp_path, context_id)
        output = build_step_text_output(
            content,
            producer=PythonValueProducer(
                kind=PythonValueProducerKind.STEP,
                producer_id=PythonValueProducerId(str(run_id)),
            ),
            repository=FilesystemPythonValueRepository(
                context_store_root(tmp_path, context_id)
            ),
            created_at=OccurredAt(1),
            private_root=private_root,
            step_index=0,
        )
        assert output.body_ref is not None
        paths.append(folded_stdout_path(private_root, 0))
    assert paths[0] != paths[1]
    assert tuple(path.read_text(encoding="utf-8") for path in paths) == contents


def test_frozen_current_value_is_read_without_rewriting(tmp_path: Path) -> None:
    fixture = (
        Path(__file__).parents[3]
        / "fixtures/persisted/python_value_repository_context_conversation_1"
    )
    root = tmp_path / "context"
    shutil.copytree(fixture, root)
    reference = PythonValueRef.model_validate_json(
        (root / "reference.json").read_bytes()
    )
    before = {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }

    graph = FilesystemPythonValueRepository(root).read(reference)
    assert materialize_python_value(graph) == {"current": ["retained", 1]}
    assert {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    } == before


def test_retained_old_value_shape_is_refused_without_rewriting(tmp_path: Path) -> None:
    fixture = Path(__file__).parents[3] / "fixtures/persisted/python_value_repository_1"
    shutil.copytree(fixture, tmp_path / "context")
    reference = PythonValueRef.model_validate_json(
        (fixture / "reference.json").read_bytes()
    )
    root = tmp_path / "context"
    before = {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }
    with pytest.raises(PythonValueCorrupt, match="manifest validation"):
        FilesystemPythonValueRepository(root).read(reference)
    assert {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    } == before


@pytest.mark.parametrize("offset", (-1, 1))
def test_other_value_revisions_are_refused_without_rewriting(
    tmp_path: Path, offset: int
) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    reference = repository.write(
        {"current": True},
        producer=_producer(),
        slot=PythonValueSlot.CONTEXT_ARGUMENTS,
        created_at=OccurredAt(1.0),
    )
    path = python_value_dir(tmp_path, reference) / "manifest.json"
    document = json.loads(path.read_bytes())
    document["format_revision"] += offset
    path.write_text(json.dumps(document))
    before = path.read_bytes()
    with pytest.raises(PythonValueCorrupt):
        materialize_python_value(repository.read(reference))
    assert path.read_bytes() == before
