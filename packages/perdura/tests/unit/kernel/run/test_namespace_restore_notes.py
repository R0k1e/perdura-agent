"""A restored namespace tells the Agent every name and Handle it could not keep."""

from __future__ import annotations

from hashlib import sha256

from perdura.abi.notice.agent_context import (
    AgentDataPlaneHandleRecovery,
    AgentHandleRecoveryOutcome,
)
from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneUnserializableOmission,
    AgentDataPlaneVariable,
    CheckpointOmissionKind,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationAvailability,
    NamespaceGenerationPayload,
    NamespaceGenerationRead,
    NamespaceGenerationRef,
    NamespaceLineageEntry,
    NamespaceManifestChecksum,
    NamespaceValueGraphUnavailableReason,
    UnavailableNamespaceValueGraph,
)
from perdura.kernel.run.generation_recovery import namespace_restore_notes
from perdura.primitive.identities import MessageId


def _entry(name: str) -> NamespaceLineageEntry:
    return NamespaceLineageEntry(
        code_run_claim_id=MessageId(f"claim-{name}"),
        generation=NamespaceGenerationRef(
            step_terminal_message_id=MessageId(f"term-{name}"),
            manifest_sha256=NamespaceManifestChecksum(
                sha256(name.encode()).hexdigest()
            ),
        ),
    )


def _variable(name: str, *, omission: str | None = None) -> AgentDataPlaneVariable:
    return AgentDataPlaneVariable(
        public_path=name,
        value_type="object",
        bounded_value_excerpt="...",
        estimated_bytes=8,
        checkpoint_omission=None
        if omission is None
        else AgentDataPlaneUnserializableOmission(
            kind=CheckpointOmissionKind.UNSERIALIZABLE, error=omission
        ),
    )


def _payload(
    *,
    availability: NamespaceGenerationAvailability = NamespaceGenerationAvailability.AVAILABLE,
    unavailable: UnavailableNamespaceValueGraph | None = None,
    variables: tuple[AgentDataPlaneVariable, ...] = (),
) -> NamespaceGenerationPayload:
    return NamespaceGenerationPayload(
        availability=availability,
        value_graph=(
            b"x" if availability is NamespaceGenerationAvailability.AVAILABLE else None
        ),
        unavailable=unavailable,
        observation=AgentDataPlaneNamespaceObservation(
            handles=(),
            variables=variables,
            functions=(),
            variable_memory_total_bytes=0,
        ),
    )


def test_first_code_with_no_saved_lineage_receives_no_restore_notes() -> None:
    assert namespace_restore_notes((), None, None) == ()


def test_unreadable_namespace_lineage_states_that_earlier_names_are_gone() -> None:
    lineage = (_entry("newest"),)

    notes = namespace_restore_notes(lineage, None, None)

    assert len(notes) == 1
    assert "empty" in notes[0]
    assert "gone" in notes[0]


def test_fallback_to_earlier_generation_states_later_changes_are_gone() -> None:
    newest, older = _entry("newest"), _entry("older")
    stored = NamespaceGenerationRead(reference=older.generation, payload=b"")

    notes = namespace_restore_notes((newest, older), stored, _payload())

    assert len(notes) == 1
    assert "later changes are gone" in notes[0]


def test_restore_notes_name_every_omitted_variable_and_unkept_handle() -> None:
    head = _entry("head")
    stored = NamespaceGenerationRead(reference=head.generation, payload=b"")
    payload = _payload(
        variables=(
            _variable("kept"),
            _variable("open_socket", omission="cannot pickle socket"),
            _variable("lock_obj", omission="cannot pickle lock"),
        )
    )
    handles = (
        AgentDataPlaneHandleRecovery(
            public_path="live_mcp",
            handle_type="MCPHandle",
            outcome=AgentHandleRecoveryOutcome.RECONCILED,
            detail="reconciled",
        ),
        AgentDataPlaneHandleRecovery(
            public_path="dead_browser",
            handle_type="BrowserPageHandle",
            outcome=AgentHandleRecoveryOutcome.DROPPED,
            detail="browser session closed on restart",
        ),
        AgentDataPlaneHandleRecovery(
            public_path="stale_shell",
            handle_type="ShellSessionHandle",
            outcome=AgentHandleRecoveryOutcome.UNRECONCILED,
            detail="session process exited",
        ),
    )

    notes = namespace_restore_notes((head,), stored, payload, handles)

    assert len(notes) == 3
    assert "open_socket, lock_obj" in notes[0]
    assert "kept" not in notes[0]
    assert (
        notes[1]
        == "dead_browser (BrowserPageHandle): browser session closed on restart"
    )
    assert notes[2] == "stale_shell (ShellSessionHandle): session process exited"


def test_unavailable_value_graph_names_reason_and_every_lost_variable() -> None:
    head = _entry("head")
    stored = NamespaceGenerationRead(reference=head.generation, payload=b"")
    payload = _payload(
        availability=NamespaceGenerationAvailability.UNAVAILABLE,
        unavailable=UnavailableNamespaceValueGraph(
            reason=NamespaceValueGraphUnavailableReason.OVER_FILE_SIZE_LIMIT,
            summary="value graph exceeded size limit",
        ),
        variables=(_variable("big_frame"), _variable("cache")),
    )

    notes = namespace_restore_notes((head,), stored, payload)

    assert len(notes) == 1
    assert "value graph exceeded size limit" in notes[0]
    assert "big_frame, cache" in notes[0]
