"""Native namespace generations keep opaque Context/Run owners confined."""

from hashlib import sha256

from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
    namespace_generation_dir,
)
from perdura.kernel.execution.namespace_generation import (
    AvailableNamespaceValueGraph,
    NamespaceGenerationManifest,
    NamespacePayloadChecksum,
)
from perdura.primitive.identities import CommandId, ContextId, MessageId, RunId


def test_native_owner_pair_roundtrips_without_interpreting_ids_as_paths(tmp_path):
    context_id = ContextId("../context/opaque")
    run_id = RunId("../../run/opaque")
    terminal = MessageId("../terminal/opaque")
    payload = b"frozen namespace bytes"
    manifest = NamespaceGenerationManifest(
        step_terminal_message_id=terminal,
        committed_command_id=CommandId("commit"),
        value_graph=AvailableNamespaceValueGraph(
            payload_size=len(payload),
            checksum=NamespacePayloadChecksum(sha256(payload).hexdigest()),
            payload=payload,
        ),
        handle_bindings=(),
        observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
    )
    store = FilesystemNamespaceGenerationStore(tmp_path)
    reference = store.write_generation(context_id, run_id, manifest)
    assert store.read(context_id, run_id, (reference,)) is not None
    path = namespace_generation_dir(tmp_path, context_id, terminal) / "manifest.json"
    assert path.resolve().is_relative_to(tmp_path.resolve())
    assert store.read(ContextId("other"), run_id, (reference,)) is None
    assert store.read(context_id, RunId("other"), (reference,)) is None
    assert store.write_generation(context_id, run_id, manifest) == reference
    store.retain_lineage(context_id, ())
    assert store.read(context_id, run_id, (reference,)) is None
