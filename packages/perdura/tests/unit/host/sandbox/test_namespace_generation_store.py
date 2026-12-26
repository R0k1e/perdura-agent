from __future__ import annotations

import json
import math
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
)
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
    demoted_namespace_generation_dir,
    namespace_generation_dir,
)
from perdura.kernel.execution.namespace_generation import (
    NAMESPACE_GENERATION_FORMAT_REVISION,
    AvailableNamespaceValueGraph,
    HeldNamespaceBuffer,
    NamespaceCodeRunOwner,
    NamespaceGenerationAvailability,
    NamespaceGenerationBaseUnavailable,
    NamespaceGenerationCorrupt,
    NamespaceGenerationDiskManifest,
    NamespaceGenerationManifest,
    NamespaceGenerationPayload,
    NamespaceGenerationRef,
    NamespaceGenerationUnreadable,
    NamespaceGenerationWriteError,
    NamespaceHandleBinding,
    NamespaceLineageEntry,
    NamespaceManifestChecksum,
    NamespacePayloadChecksum,
    NamespaceSizeContribution,
    NamespaceValueGraphUnavailableReason,
    UnavailableNamespaceValueGraph,
)
from perdura.kernel.execution.namespace_publication import NamespacePublication
from perdura.kernel.execution.namespace_transport import (
    decode_generation,
    encode_generation,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    RunId,
    StepId,
)

_CONTEXT_ID = ContextId("context-1")
_RUN_ID = RunId("run-1")
_OTHER_RUN_ID = RunId("run-2")


def _observation() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(),
        variable_memory_total_bytes=0,
    )


def _manifest(
    terminal_id: str,
    value_graph: bytes,
    *,
    handles: tuple[NamespaceHandleBinding, ...] = (),
    observation: AgentDataPlaneNamespaceObservation | None = None,
) -> NamespaceGenerationManifest:
    return NamespaceGenerationManifest(
        step_terminal_message_id=MessageId(terminal_id),
        committed_command_id=CommandId(f"commit-{terminal_id}"),
        value_graph=AvailableNamespaceValueGraph(
            payload_size=len(value_graph),
            checksum=NamespacePayloadChecksum(sha256(value_graph).hexdigest()),
            payload=value_graph,
        ),
        handle_bindings=handles,
        observation=observation if observation is not None else _observation(),
    )


def _payload(
    store: FilesystemNamespaceGenerationStore,
    references: tuple[NamespaceGenerationRef, ...],
) -> NamespaceGenerationPayload | None:
    restored = store.read(_CONTEXT_ID, _RUN_ID, references)
    if restored is None:
        return None
    return NamespaceGenerationPayload.model_validate(
        decode_generation(restored.payload)
    )


def test_code_generation_checks_claim_ownership_without_aliasing_legacy_runs(
    tmp_path: Path,
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    owner = NamespaceCodeRunOwner(claim_id=MessageId(_RUN_ID))
    same_text_as_run = store.write_generation(
        _CONTEXT_ID, owner, _manifest("code-terminal", b"code-state")
    )
    legacy = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest("step-terminal", b"step-state")
    )

    legacy_manifest = json.loads(
        (
            namespace_generation_dir(tmp_path, _CONTEXT_ID, "step-terminal")
            / "manifest.json"
        ).read_bytes()
    )
    assert legacy_manifest["run_id"] == _RUN_ID
    assert "code_run_claim_id" not in legacy_manifest
    assert store.read(_CONTEXT_ID, owner, (same_text_as_run,)) is not None
    assert store.read(_CONTEXT_ID, _RUN_ID, (same_text_as_run,)) is None
    assert store.read(_CONTEXT_ID, owner, (legacy,)) is None
    assert store.read(_CONTEXT_ID, _RUN_ID, (legacy,)) is not None


def test_generation_keeps_the_existing_nonfinite_handle_identity_domain(
    tmp_path: Path,
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    binding = NamespaceHandleBinding(
        public_path="handle",
        handle_type="test",
        identity=(("value", math.inf),),
    )

    reference = store.write_generation(
        _CONTEXT_ID,
        _RUN_ID,
        _manifest("terminal-identity", b"value", handles=(binding,)),
    )
    restored = _payload(store, (reference,))

    assert restored is not None
    assert restored.handle_bindings == (binding,)


@pytest.mark.parametrize("same_content", [True, False])
def test_concurrent_generation_publication_resolves_one_immutable_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    same_content: bool,
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    barrier = Barrier(2)
    original_replace = os.replace

    def overlap_publications(source: Path, target: Path) -> None:
        barrier.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        original_replace(source, target)

    monkeypatch.setattr(os, "replace", overlap_publications)
    bodies = (b"first", b"first" if same_content else b"second")
    with ThreadPoolExecutor(max_workers=2) as executor:
        writers = tuple(
            executor.submit(
                store.write_generation,
                _CONTEXT_ID,
                _RUN_ID,
                _manifest("terminal-race", body),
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
            isinstance(failure, NamespaceGenerationCorrupt)
            for failure in failures
            if failure is not None
        )
    successful = next(
        writer.result() for writer in writers if writer.exception() is None
    )
    restored = _payload(store, (successful,))
    assert restored is not None
    assert restored.value_graph in bodies


def test_generations_are_immutable_and_selected_only_by_committed_references(
    tmp_path: Path,
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    first = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest("terminal-1", b"one")
    )
    second = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest("terminal-2", b"two")
    )

    assert (
        namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-1") / "manifest.json"
    ).is_file()
    assert (
        namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-2") / "manifest.json"
    ).is_file()
    selected = _payload(store, (first,))

    assert selected is not None
    assert selected.value_graph == b"one"
    assert store.read(_CONTEXT_ID, _RUN_ID, ()) is None
    latest = _payload(store, (second, first))
    assert latest is not None
    assert latest.value_graph == b"two"


def test_invalid_newest_manifest_falls_back_without_mixing_its_lanes(
    tmp_path: Path,
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    older = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest("terminal-1", b"older")
    )
    newer = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest("terminal-2", b"newer")
    )
    (
        namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-2") / "manifest.json"
    ).write_text("{}", encoding="utf-8")

    selected = store.read(_CONTEXT_ID, _RUN_ID, (newer, older))

    assert selected is not None
    assert selected.reference == older
    payload = NamespaceGenerationPayload.model_validate(
        decode_generation(selected.payload)
    )
    assert payload.value_graph == b"older"


@pytest.mark.parametrize(
    "lane",
    ["manifest.json", "handles.jsonl", "observation.json", "value-graph.cloudpickle"],
)
def test_a_generation_that_cannot_be_read_is_not_passed_over(
    tmp_path: Path, lane: str
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    older, newest = (
        store.write_generation(_CONTEXT_ID, _RUN_ID, _manifest(name, name.encode()))
        for name in ("older", "newest")
    )
    directory = namespace_generation_dir(tmp_path, _CONTEXT_ID, MessageId("newest"))
    path = directory / lane
    path.unlink()
    path.symlink_to(path)
    with pytest.raises(NamespaceGenerationUnreadable, match="It is kept"):
        store.read(_CONTEXT_ID, _RUN_ID, (newest, older))


def test_corrupt_handle_record_drops_only_that_record(tmp_path: Path) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    reference = store.write_generation(
        _CONTEXT_ID,
        _RUN_ID,
        _manifest(
            "terminal-1",
            b"value",
            handles=(
                NamespaceHandleBinding(
                    public_path="first",
                    handle_type="demo",
                    identity=(("id", "one"),),
                ),
                NamespaceHandleBinding(
                    public_path="second",
                    handle_type="demo",
                    identity=(("id", "two"),),
                ),
            ),
        ),
    )
    handles_path = (
        namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-1") / "handles.jsonl"
    )
    first, second = handles_path.read_text(encoding="utf-8").splitlines()
    handles_path.write_text(
        f"{first}\nnot-json\n{second}\n",
        encoding="utf-8",
    )

    selected = _payload(store, (reference,))

    assert selected is not None
    assert tuple(binding.public_path for binding in selected.handle_bindings) == (
        "first",
        "second",
    )


def test_corrupt_value_graph_keeps_generation_but_never_borrows_older_lane(
    tmp_path: Path,
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    older = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest("terminal-1", b"older")
    )
    newer = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest("terminal-2", b"newer")
    )
    value_path = (
        namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-2")
        / "value-graph.cloudpickle"
    )
    value_path.write_bytes(b"corrupt")

    selected = store.read(_CONTEXT_ID, _RUN_ID, (newer, older))

    assert selected is not None
    assert selected.reference == newer
    payload = NamespaceGenerationPayload.model_validate(
        decode_generation(selected.payload)
    )
    assert payload.availability is NamespaceGenerationAvailability.UNAVAILABLE
    assert payload.value_graph is None


def test_an_unreadable_handle_lane_keeps_the_value_graph_available(
    tmp_path: Path,
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    reference = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest("terminal-1", b"one")
    )
    handles_path = (
        namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-1") / "handles.jsonl"
    )
    handles_path.unlink()

    selected = store.read(_CONTEXT_ID, _RUN_ID, (reference,))

    assert selected is not None
    payload = NamespaceGenerationPayload.model_validate(
        decode_generation(selected.payload)
    )
    assert payload.availability is NamespaceGenerationAvailability.AVAILABLE
    assert payload.value_graph == b"one"
    assert payload.handle_bindings == ()


def test_an_unreadable_observation_lane_keeps_the_value_graph_available(
    tmp_path: Path,
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    reference = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest("terminal-1", b"one")
    )
    observation_path = (
        namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-1")
        / "observation.json"
    )
    observation_path.unlink()

    selected = store.read(_CONTEXT_ID, _RUN_ID, (reference,))

    assert selected is not None
    payload = NamespaceGenerationPayload.model_validate(
        decode_generation(selected.payload)
    )
    assert payload.availability is NamespaceGenerationAvailability.AVAILABLE
    assert payload.value_graph == b"one"
    assert payload.observation == _observation()


def _entry(
    reference: NamespaceGenerationRef, *, run_id: RunId = _RUN_ID
) -> NamespaceLineageEntry:
    return NamespaceLineageEntry(
        run_id=run_id,
        step_id=StepId(f"step-{reference.step_terminal_message_id}"),
        generation=reference,
    )


def test_a_lineage_keeps_its_head_and_demotes_its_predecessor(
    tmp_path: Path,
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    oldest = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest("terminal-1", b"one")
    )
    predecessor = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest("terminal-2", b"two")
    )
    head = store.write_generation(
        _CONTEXT_ID, _OTHER_RUN_ID, _manifest("terminal-3", b"three")
    )

    store.retain_lineage(
        _CONTEXT_ID,
        (_entry(head, run_id=_OTHER_RUN_ID), _entry(predecessor)),
    )

    assert namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-3").is_dir()
    assert not namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-2").exists()
    assert demoted_namespace_generation_dir(
        tmp_path, _CONTEXT_ID, "terminal-2"
    ).is_dir()
    assert not namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-1").exists()
    assert store.read(_CONTEXT_ID, _RUN_ID, (oldest,)) is None
    demoted = _payload(store, (predecessor,))
    assert demoted is not None
    assert demoted.value_graph == b"two"
    assert store.read(_CONTEXT_ID, _OTHER_RUN_ID, (head,)) is not None


def test_an_empty_lineage_leaves_no_published_generation(tmp_path: Path) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    uncommitted = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest("terminal-orphan", b"orphan")
    )

    store.retain_lineage(_CONTEXT_ID, ())

    assert store.read(_CONTEXT_ID, _RUN_ID, (uncommitted,)) is None


def test_a_contexts_demoted_generations_keep_only_its_retained_set(
    tmp_path: Path,
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    first = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest("terminal-1", b"one")
    )
    second = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest("terminal-2", b"two")
    )
    head = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest("terminal-3", b"three")
    )
    store.retain_lineage(_CONTEXT_ID, (_entry(head), _entry(second), _entry(first)))

    store.remove_orphans(_CONTEXT_ID, (head, second))

    assert _payload(store, (second,)) is not None
    assert store.read(_CONTEXT_ID, _RUN_ID, (first,)) is None
    assert _payload(store, (head,)) is not None


def test_unknown_reference_is_a_non_mutating_miss(tmp_path: Path) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    reference = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest("terminal-1", b"one")
    )
    manifest_path = (
        namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-1") / "manifest.json"
    )
    before = manifest_path.read_bytes()
    wrong = reference.model_copy(
        update={"manifest_sha256": NamespaceManifestChecksum("0" * 64)}
    )

    assert store.read(_CONTEXT_ID, _RUN_ID, (wrong,)) is None
    assert manifest_path.read_bytes() == before


@pytest.mark.parametrize("identity", ["../escape", "nested/task", ".", ""])
def test_store_confines_opaque_context_and_run_identities(
    tmp_path: Path, identity: str
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    context_id, run_id = ContextId(identity), RunId(identity)
    if not identity:
        with pytest.raises(NamespaceGenerationWriteError):
            store.write_generation(context_id, run_id, _manifest("terminal", b"value"))
        assert list(tmp_path.rglob("manifest.json")) == []
        return
    reference = store.write_generation(
        context_id, run_id, _manifest("terminal", b"value")
    )
    path = namespace_generation_dir(tmp_path, context_id, "terminal") / "manifest.json"

    assert tmp_path.resolve() in path.resolve().parents
    assert path.is_file()
    restored = store.read(context_id, run_id, (reference,))
    assert restored is not None
    payload = NamespaceGenerationPayload.model_validate(
        decode_generation(restored.payload)
    )
    assert payload.value_graph == b"value"


_RETAINED_GENERATION = (
    Path(__file__).resolve().parents[3]
    / "fixtures"
    / "persisted"
    / "namespace_generation_1"
)
_RETAINED_CONTEXT_ID = ContextId("context-compat")
_RETAINED_RUN_ID = RunId("run-compat")


def _manifest_with_buffers(
    terminal_id: str, skeleton: bytes, buffers: tuple[bytes, ...]
) -> NamespaceGenerationManifest:
    manifest = _manifest(terminal_id, skeleton)
    assert isinstance(manifest.value_graph, AvailableNamespaceValueGraph)
    return manifest.model_copy(
        update={
            "value_graph": manifest.value_graph.model_copy(update={"buffers": buffers})
        }
    )


def _disk_manifest(directory: Path) -> NamespaceGenerationDiskManifest:
    return NamespaceGenerationDiskManifest.model_validate_json(
        (directory / "manifest.json").read_bytes()
    )


def test_buffers_are_stored_one_file_each_and_read_back_in_order(
    tmp_path: Path,
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    buffers = (b"a" * 5000, b"b" * 7000, b"a" * 5000)
    reference = store.write_generation(
        _CONTEXT_ID, _RUN_ID, _manifest_with_buffers("terminal-1", b"skeleton", buffers)
    )
    directory = namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-1")

    disk = _disk_manifest(directory)
    assert [
        (buffer.ordinal, buffer.payload_size, buffer.sha256)
        for buffer in disk.value_graph_buffers
    ] == [
        (ordinal, len(buffer), sha256(buffer).hexdigest())
        for ordinal, buffer in enumerate(buffers)
    ]
    assert sorted(path.name for path in (directory / "buffers").iterdir()) == [
        "0.bin",
        "1.bin",
        "2.bin",
    ]
    payload = _payload(store, (reference,))
    assert payload is not None
    assert payload.value_graph == b"skeleton"
    assert payload.value_graph_buffers == buffers


def _held(buffer: bytes) -> HeldNamespaceBuffer:
    return HeldNamespaceBuffer(
        payload_size=len(buffer),
        sha256=NamespacePayloadChecksum(sha256(buffer).hexdigest()),
    )


@pytest.mark.parametrize("demoted", [False, True], ids=["head", "demoted"])
def test_a_held_buffer_is_the_file_of_the_generation_it_continues(
    tmp_path: Path, demoted: bool
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    kept, replaced = b"k" * 5000, b"r" * 7000
    first = store.write_generation(
        _CONTEXT_ID,
        _RUN_ID,
        _manifest_with_buffers("terminal-1", b"skeleton-1", (kept, replaced)),
    )
    first_directory = namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-1")
    kept_inode = (first_directory / "buffers" / "0.bin").stat().st_ino
    if demoted:
        head = store.write_generation(
            _CONTEXT_ID, _RUN_ID, _manifest("terminal-head", b"head")
        )
        store.retain_lineage(_CONTEXT_ID, (_entry(head), _entry(first)))
        assert not first_directory.exists()
    changed = b"c" * 6000

    second = store.write_generation(
        _CONTEXT_ID,
        _RUN_ID,
        _manifest_with_buffers("terminal-2", b"skeleton-2", (_held(kept), changed)),
        base=first,
    )

    directory = namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-2")
    assert (directory / "buffers" / "0.bin").stat().st_ino == kept_inode
    payload = _payload(store, (second,))
    assert payload is not None
    assert payload.value_graph_buffers == (kept, changed)
    first_payload = _payload(store, (first,))
    assert first_payload is not None
    assert first_payload.value_graph_buffers == (kept, replaced)


@pytest.mark.anyio
async def test_publication_reuses_legacy_buffers_and_recaptures_if_the_base_disappears(
    tmp_path: Path,
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    data = b"buffer" * 1000
    first = store.write_generation(
        _CONTEXT_ID,
        _RUN_ID,
        _manifest_with_buffers("legacy", b"skeleton", (data,)),
    )
    first_path = namespace_generation_dir(tmp_path, _CONTEXT_ID, "legacy")
    original = store.read(_CONTEXT_ID, _RUN_ID, (first,))
    assert original is not None
    publication = NamespacePublication(store, _CONTEXT_ID)
    publication.continue_from(original)
    buffer = _held(data)
    captures: list[frozenset[NamespacePayloadChecksum]] = []

    async def dump(*, held_buffers: frozenset[NamespacePayloadChecksum]) -> bytes:
        captures.append(held_buffers)
        return encode_generation(
            NamespaceGenerationPayload(
                availability=NamespaceGenerationAvailability.AVAILABLE,
                value_graph=b"skeleton",
                value_graph_buffers=(
                    buffer if buffer.sha256 in held_buffers else data,
                ),
                observation=_observation(),
            )
        )

    second, _ = await publication.publish(
        dump,
        owner=NamespaceCodeRunOwner(claim_id=MessageId("code-claim")),
        terminal_message_id=MessageId("code-terminal"),
        command_id=CommandId("code-command"),
    )
    assert captures == [frozenset({buffer.sha256})]
    second_path = namespace_generation_dir(
        tmp_path, _CONTEXT_ID, second.step_terminal_message_id
    )
    assert os.path.samefile(
        first_path / "buffers" / "0.bin", second_path / "buffers" / "0.bin"
    )

    shutil.rmtree(second_path)
    next_owner = NamespaceCodeRunOwner(claim_id=MessageId("next-claim"))
    third, _ = await publication.publish(
        dump,
        owner=next_owner,
        terminal_message_id=MessageId("next-terminal"),
        command_id=CommandId("next-command"),
    )
    assert captures[1:] == [frozenset({buffer.sha256}), frozenset()]
    restored = store.read(_CONTEXT_ID, next_owner, (third,))
    assert restored is not None
    assert decode_generation(restored.payload).value_graph_buffers == (data,)


def test_a_held_buffer_the_continued_generation_lacks_publishes_nothing(
    tmp_path: Path,
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    first = store.write_generation(
        _CONTEXT_ID,
        _RUN_ID,
        _manifest_with_buffers("terminal-1", b"skeleton-1", (b"k" * 5000,)),
    )

    with pytest.raises(NamespaceGenerationBaseUnavailable):
        store.write_generation(
            _CONTEXT_ID,
            _RUN_ID,
            _manifest_with_buffers(
                "terminal-2", b"skeleton-2", (_held(b"other" * 1000),)
            ),
            base=first,
        )

    terminal = namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-2")
    assert not terminal.exists()
    assert [path.name for path in terminal.parent.iterdir()] == [
        namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-1").name
    ]


def test_a_damaged_buffer_makes_only_the_value_graph_unavailable(
    tmp_path: Path,
) -> None:
    binding = NamespaceHandleBinding(
        public_path="session",
        handle_type="ShellSessionHandle",
        identity=(("session_id", "session-7"),),
    )
    store = FilesystemNamespaceGenerationStore(tmp_path)
    manifest = _manifest_with_buffers("terminal-1", b"skeleton", (b"x" * 5000,))
    reference = store.write_generation(
        _CONTEXT_ID,
        _RUN_ID,
        manifest.model_copy(update={"handle_bindings": (binding,)}),
    )
    directory = namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-1")
    (directory / "buffers" / "0.bin").write_bytes(b"y" * 5000)

    payload = _payload(store, (reference,))

    assert payload is not None
    assert payload.availability is NamespaceGenerationAvailability.UNAVAILABLE
    assert payload.unavailable is not None
    assert payload.unavailable.reason is NamespaceValueGraphUnavailableReason.CORRUPT
    assert payload.handle_bindings == (binding,)


def test_an_unavailable_reason_is_stored_with_its_contributors(
    tmp_path: Path,
) -> None:
    unavailable = UnavailableNamespaceValueGraph(
        reason=NamespaceValueGraphUnavailableReason.OVER_FILE_SIZE_LIMIT,
        summary="over the limit",
        contributors=(NamespaceSizeContribution(public_path="blob", size_bytes=9),),
        limit_bytes=4,
    )
    store = FilesystemNamespaceGenerationStore(tmp_path)
    reference = store.write_generation(
        _CONTEXT_ID,
        _RUN_ID,
        _manifest("terminal-1", b"unused").model_copy(
            update={"value_graph": unavailable}
        ),
    )

    payload = _payload(store, (reference,))

    assert payload is not None
    assert payload.unavailable == unavailable
    assert payload.value_graph is None


def test_a_manifest_of_another_revision_is_not_used(tmp_path: Path) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    store.write_generation(_CONTEXT_ID, _RUN_ID, _manifest("terminal-1", b"one"))
    directory = namespace_generation_dir(tmp_path, _CONTEXT_ID, "terminal-1")
    stored = json.loads((directory / "manifest.json").read_bytes())
    stored["format_revision"] = NAMESPACE_GENERATION_FORMAT_REVISION - 1
    rewritten = json.dumps(stored, sort_keys=True, separators=(",", ":")).encode()
    (directory / "manifest.json").write_bytes(rewritten)
    reference = NamespaceGenerationRef(
        step_terminal_message_id=MessageId("terminal-1"),
        manifest_sha256=NamespaceManifestChecksum(sha256(rewritten).hexdigest()),
    )

    assert store.read(_CONTEXT_ID, _RUN_ID, (reference,)) is None


def test_the_retained_generation_reads_back_and_is_left_as_written(
    tmp_path: Path,
) -> None:
    root = tmp_path / "instance"
    reference = NamespaceGenerationRef.model_validate_json(
        (_RETAINED_GENERATION / "reference.json").read_bytes()
    )
    # The fixture fixes the generation's bytes; where a generation is
    # published is the current layout's, so the directory is placed there.
    (retained,) = _RETAINED_GENERATION.glob("contexts/*/namespace/*")
    directory = namespace_generation_dir(
        root, _RETAINED_CONTEXT_ID, reference.step_terminal_message_id
    )
    shutil.copytree(retained, directory)
    written = {
        path.relative_to(directory): path.read_bytes()
        for path in directory.rglob("*")
        if path.is_file()
    }

    restored = FilesystemNamespaceGenerationStore(root).read(
        _RETAINED_CONTEXT_ID, _RETAINED_RUN_ID, (reference,)
    )

    assert restored is not None
    payload = NamespaceGenerationPayload.model_validate(
        decode_generation(restored.payload)
    )
    assert payload.availability is NamespaceGenerationAvailability.AVAILABLE
    assert payload.value_graph_buffers
    assert {
        path.relative_to(directory): path.read_bytes()
        for path in directory.rglob("*")
        if path.is_file()
    } == written
