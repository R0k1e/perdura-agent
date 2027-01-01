"""Non-executable namespace metadata beside opaque Python graph segments."""

from __future__ import annotations

from hashlib import sha256
from typing import Annotated

from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneNamespaceObservation,
)
from perdura.kernel.execution.namespace_generation import (
    AvailableNamespaceValueGraph,
    HeldNamespaceBuffer,
    NamespaceGenerationAvailability,
    NamespaceGenerationManifest,
    NamespaceGenerationPayload,
    NamespaceGraphBuffer,
    NamespaceHandleBinding,
    NamespacePayloadChecksum,
    NamespaceRestorePayload,
    RestoredHandleBinding,
    UnavailableNamespaceValueGraph,
    dump_namespace,
)
from perdura.primitive.identities import CommandId, MessageId
from pydantic import BaseModel, ConfigDict, Field

_PREFIX = b"perdura.namespace\x00"
_LENGTH_BYTES = 8


class _Segment(BaseModel):
    """One graph segment; a held buffer is described and carries no bytes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    size: Annotated[int, Field(ge=0)]
    checksum: NamespacePayloadChecksum
    held: bool = False

    @classmethod
    def describe(cls, payload: bytes) -> _Segment:
        return cls(
            size=len(payload),
            checksum=NamespacePayloadChecksum(sha256(payload).hexdigest()),
        )

    @classmethod
    def describe_buffer(cls, buffer: NamespaceGraphBuffer) -> _Segment:
        if isinstance(buffer, HeldNamespaceBuffer):
            return cls(size=buffer.payload_size, checksum=buffer.sha256, held=True)
        return cls.describe(buffer)


class _GenerationMetadata(BaseModel):
    # Handle identities admit non-finite floats; JSON null would lose their value.
    model_config = ConfigDict(frozen=True, extra="forbid", ser_json_inf_nan="constants")

    availability: NamespaceGenerationAvailability
    unavailable: UnavailableNamespaceValueGraph | None
    handle_bindings: tuple[NamespaceHandleBinding, ...]
    observation: AgentDataPlaneNamespaceObservation
    value_graph: _Segment | None
    buffers: tuple[_Segment, ...]


def encode_generation(generation: NamespaceGenerationPayload) -> bytes:
    """Frame JSON metadata and graph bytes without executing reconstruction."""
    graph = generation.value_graph
    metadata = (
        _GenerationMetadata(
            availability=generation.availability,
            unavailable=generation.unavailable,
            handle_bindings=generation.handle_bindings,
            observation=generation.observation,
            value_graph=None if graph is None else _Segment.describe(graph),
            buffers=tuple(
                _Segment.describe_buffer(buffer)
                for buffer in generation.value_graph_buffers
            ),
        )
        .model_dump_json()
        .encode("utf-8")
    )
    return b"".join(
        (
            _PREFIX,
            len(metadata).to_bytes(_LENGTH_BYTES, "big"),
            metadata,
            b"" if graph is None else graph,
            *(
                buffer
                for buffer in generation.value_graph_buffers
                if isinstance(buffer, bytes)
            ),
        )
    )


def decode_generation(payload: bytes) -> NamespaceGenerationPayload:
    """Validate JSON and segment integrity; never decode the Python graph."""
    header_size = len(_PREFIX) + _LENGTH_BYTES
    if len(payload) < header_size or payload[: len(_PREFIX)] != _PREFIX:
        raise ValueError("Invalid namespace metadata frame")
    metadata_size = int.from_bytes(payload[len(_PREFIX) : header_size], "big")
    metadata_end = header_size + metadata_size
    if metadata_end > len(payload):
        raise ValueError("Truncated namespace metadata document")
    metadata = _GenerationMetadata.model_validate_json(
        payload[header_size:metadata_end]
    )
    offset = metadata_end

    def segment(descriptor: _Segment) -> bytes:
        nonlocal offset
        end = offset + descriptor.size
        if end > len(payload):
            raise ValueError("Truncated namespace graph segment")
        value = payload[offset:end]
        if sha256(value).hexdigest() != descriptor.checksum:
            raise ValueError("Namespace graph segment checksum mismatch")
        offset = end
        return value

    def graph_buffer(descriptor: _Segment) -> NamespaceGraphBuffer:
        if descriptor.held:
            return HeldNamespaceBuffer(
                payload_size=descriptor.size, sha256=descriptor.checksum
            )
        return segment(descriptor)

    graph = None if metadata.value_graph is None else segment(metadata.value_graph)
    buffers = tuple(graph_buffer(descriptor) for descriptor in metadata.buffers)
    if offset != len(payload):
        raise ValueError("Namespace frame has undeclared bytes")
    return NamespaceGenerationPayload(
        availability=metadata.availability,
        unavailable=metadata.unavailable,
        value_graph=graph,
        value_graph_buffers=buffers,
        handle_bindings=metadata.handle_bindings,
        observation=metadata.observation,
    )


def encode_namespace_restore(
    generation: NamespaceGenerationPayload,
    *,
    handles: tuple[RestoredHandleBinding, ...],
) -> bytes:
    """Build the restore IPC payload after storage and Handle recovery."""
    buffers = tuple(
        buffer for buffer in generation.value_graph_buffers if isinstance(buffer, bytes)
    )
    if len(buffers) != len(generation.value_graph_buffers):
        raise ValueError("A read namespace generation must carry every buffer's bytes")
    return dump_namespace(
        NamespaceRestorePayload(
            value_graph=generation.value_graph,
            value_graph_buffers=buffers,
            handles=handles,
            previous_functions=generation.observation.functions,
            previous_variables=generation.observation.variables,
        )
    )


def build_namespace_generation_manifest(
    encoded_payload: bytes,
    *,
    terminal_message_id: MessageId,
    command_id: CommandId,
) -> NamespaceGenerationManifest:
    """Bind a captured namespace to its producer's actual terminal fact."""
    generation = decode_generation(encoded_payload)
    graph = generation.value_graph
    if generation.availability is NamespaceGenerationAvailability.AVAILABLE:
        if graph is None:
            raise ValueError("Available namespace generation requires a value graph")
        value_graph = AvailableNamespaceValueGraph(
            payload_size=len(graph),
            checksum=NamespacePayloadChecksum(sha256(graph).hexdigest()),
            payload=graph,
            buffers=generation.value_graph_buffers,
        )
    else:
        if generation.unavailable is None:
            raise ValueError("Unavailable namespace generation requires a reason")
        value_graph = generation.unavailable
    return NamespaceGenerationManifest(
        step_terminal_message_id=terminal_message_id,
        committed_command_id=command_id,
        value_graph=value_graph,
        handle_bindings=generation.handle_bindings,
        observation=generation.observation,
    )
