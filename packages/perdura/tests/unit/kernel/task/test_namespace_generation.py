"""Behavior contracts for generation/value/Handle separation."""

from __future__ import annotations

from hashlib import sha256

import pytest
from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.kernel.execution.namespace_generation import (
    AvailableNamespaceValueGraph,
    NamespaceGenerationAvailability,
    NamespaceGenerationManifest,
    NamespaceGenerationPayload,
    NamespaceHandleBinding,
    NamespacePayloadChecksum,
    NamespaceValueGraphUnavailableReason,
    UnavailableNamespaceValueGraph,
)
from perdura.primitive.identities import CommandId, MessageId


def _observation() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(),
        variable_memory_total_bytes=0,
    )


def test_unavailable_value_graph_keeps_handle_bindings_and_observation() -> None:
    binding = NamespaceHandleBinding(
        public_path="session",
        handle_type="ShellSessionHandle",
        identity=(("session_id", "session-7"),),
    )
    payload = NamespaceGenerationPayload(
        availability=NamespaceGenerationAvailability.UNAVAILABLE,
        unavailable=UnavailableNamespaceValueGraph(
            reason=NamespaceValueGraphUnavailableReason.SERIALIZATION_FAILED,
            summary="value graph serialization failed",
        ),
        handle_bindings=(binding,),
        observation=_observation(),
    )

    assert payload.value_graph is None
    assert payload.handle_bindings == (binding,)
    assert payload.observation == _observation()


def test_available_value_graph_is_a_single_full_snapshot() -> None:
    encoded = b"full-snapshot"
    graph = AvailableNamespaceValueGraph(
        payload_size=len(encoded),
        checksum=NamespacePayloadChecksum(sha256(encoded).hexdigest()),
        payload=encoded,
    )
    manifest = NamespaceGenerationManifest(
        step_terminal_message_id=MessageId("step-terminal"),
        committed_command_id=CommandId("step-exit"),
        value_graph=graph,
        handle_bindings=(),
        observation=_observation(),
    )

    assert manifest.value_graph.payload == encoded
    assert manifest.value_graph.payload_size == len(encoded)


def test_an_unavailable_payload_states_its_reason() -> None:
    assert NamespaceValueGraphUnavailableReason.CORRUPT.value == "corrupt"
    with pytest.raises(ValueError):
        NamespaceGenerationPayload(
            availability=NamespaceGenerationAvailability.UNAVAILABLE,
            observation=_observation(),
        )
