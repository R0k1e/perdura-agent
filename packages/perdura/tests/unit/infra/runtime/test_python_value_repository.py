import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.python_value import (
    PythonValueRef,
)
from perdura.infra.persistence.instance.store_layout import store_resources_root
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
    legacy_values,
    legacy_values_root,
)
from perdura.infra.runtime.sandbox.python_value import materialize_python_value
from perdura.kernel.execution.python_value import (
    PythonValueCorrupt,
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
    PythonValueUnavailable,
)
from perdura.primitive.identities import (
    OccurredAt,
    OperationId,
    StepId,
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


def _content_path(root: Path, reference: PythonValueRef) -> Path:
    assert reference.digest is not None
    return (
        store_resources_root(root) / "sha256" / reference.digest[:2] / reference.digest
    )


@pytest.mark.parametrize("same_content", [True, False])
def test_concurrent_writes_of_one_slot_each_read_their_own_bytes(
    tmp_path: Path,
    same_content: bool,
) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    barrier = Barrier(2)
    bodies = ("first", "first" if same_content else "second")

    def write(body: str) -> PythonValueRef:
        barrier.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        return repository.write_text(
            body,
            producer=_producer(),
            slot=PythonValueSlot.CONTEXT_ARGUMENTS,
            created_at=OccurredAt(1_753_776_000.0),
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        references = tuple(executor.map(write, bodies))

    assert references[0].python_value_id == references[1].python_value_id
    assert (references[0] == references[1]) is same_content
    assert tuple(repository.read_text(reference) for reference in references) == bodies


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
    assert _content_path(tmp_path, reference).is_file()
    assert not legacy_values_root(tmp_path).exists()
    assert (
        materialize_python_value(
            FilesystemPythonValueRepository(tmp_path).read(reference)
        )
        == order
    )


def test_discard_removes_only_the_named_bytes(tmp_path: Path) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    kept = repository.write(
        _Order(symbol="BTC", usd=59_900),
        producer=_producer(),
        slot=PythonValueSlot.CONTEXT_ARGUMENTS,
        created_at=OccurredAt(1_753_776_000.0),
    )
    discarded = repository.write(
        _Order(symbol="ETH", usd=2_900),
        producer=_producer(),
        slot=PythonValueSlot.CODE_ARGUMENTS,
        created_at=OccurredAt(1_753_776_001.0),
    )
    assert discarded.digest is not None

    assert repository.discard(frozenset({discarded.digest})) == (discarded.digest,)
    assert repository.discard(frozenset({discarded.digest})) == ()
    assert materialize_python_value(repository.read(kept)) == _Order(
        symbol="BTC", usd=59_900
    )
    with pytest.raises(PythonValueUnavailable):
        repository.read(discarded)


def test_a_read_names_missing_and_corrupt_values(tmp_path: Path) -> None:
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
    payload_path = _content_path(tmp_path, corrupt)
    payload = payload_path.read_bytes()
    payload_path.chmod(0o600)
    payload_path.write_bytes(bytes((payload[0] ^ 1,)) + payload[1:])
    _content_path(tmp_path, missing).unlink()

    assert materialize_python_value(repository.read(readable)) == _Order(
        symbol="BTC", usd=59_900
    )
    with pytest.raises(PythonValueCorrupt):
        materialize_python_value(repository.read(corrupt))
    with pytest.raises(PythonValueUnavailable):
        materialize_python_value(repository.read(missing))


def _step_producer() -> PythonValueProducer:
    return PythonValueProducer(
        kind=PythonValueProducerKind.STEP,
        producer_id=StepId("step-text-body"),
    )


def test_a_text_body_is_stored_beside_value_graphs(tmp_path: Path) -> None:
    """LARGE-VALUE-001/004 (a-large-durable-value-is-stored-once).

    A durable text body shares the value graphs' store and identity
    derivation; only its bytes differ.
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
    assert _content_path(tmp_path, reference).read_bytes() == body.encode("utf-8")
    assert repository.fingerprint(reference) == reference.digest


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
    assert first.digest == sha256(body.encode("utf-8")).hexdigest()
    assert repository.read_text(first) == body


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
def test_other_legacy_value_revisions_are_refused_without_rewriting(
    tmp_path: Path, offset: int
) -> None:
    fixture = (
        Path(__file__).parents[3]
        / "fixtures/persisted/python_value_repository_context_conversation_1"
    )
    root = tmp_path / "context"
    shutil.copytree(fixture, root)
    reference = PythonValueRef.model_validate_json(
        (root / "reference.json").read_bytes()
    )
    path = legacy_values_root(root) / reference.python_value_id / "manifest.json"
    path.chmod(0o600)
    document = json.loads(path.read_bytes())
    document["format_revision"] += offset
    path.write_text(json.dumps(document))
    before = path.read_bytes()
    with pytest.raises(PythonValueCorrupt):
        materialize_python_value(FilesystemPythonValueRepository(root).read(reference))
    assert path.read_bytes() == before
    assert legacy_values(root) == ()
