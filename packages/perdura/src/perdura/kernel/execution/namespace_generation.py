"""Typed namespace generation contract owned by the Host execution boundary."""

from __future__ import annotations

import io
import pickle
from collections.abc import Callable, Iterator, Mapping
from enum import StrEnum, unique
from hashlib import sha256
from pickle import PickleBuffer
from types import MappingProxyType
from typing import Annotated, BinaryIO, NewType, Protocol, Self

import cloudpickle
from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.agent_context import (
    AgentDataPlaneFunction,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneVariable,
)
from perdura.abi.tool.handle_status import HandleStates
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    RunId,
    StepId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

NAMESPACE_GENERATION_FORMAT_ID = "perdura.namespace-generation"
NAMESPACE_GENERATION_FORMAT_REVISION = 1
_NonEmptyText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1),
]
_Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
NamespacePayloadChecksum = NewType("NamespacePayloadChecksum", _Sha256Hex)
NamespaceManifestChecksum = NewType("NamespaceManifestChecksum", _Sha256Hex)

# The structural route to one Handle inside a Task namespace: the first
# segment is always the public name a durable name is bound under; every
# later segment is a dict key or a list/tuple index one level further in. A single-segment
# path names a bare top-level binding.
NamespacePath = tuple[str | int, ...]


def render_namespace_path(path: NamespacePath) -> str:
    """Render a structural namespace path as the subscript chain to reach it.

    A single-segment path renders as the bare name, the same text as its
    ``public_path``. A longer path appends one
    bracketed, ``repr``-quoted subscript per remaining segment -- the exact
    text the Agent would type to reach the value (``download_handles[0]``,
    ``profiles['main']``).
    """

    if not path:
        raise ValueError(
            "location=kernel.task.namespace_generation.render_namespace_path; "
            "reason=path must be non-empty"
        )
    head, *rest = path
    return f"{head}" + "".join(f"[{step!r}]" for step in rest)


def dump_namespace(value: object, *, substitute: Substitution | None = None) -> bytes:
    """Encode a Python graph for reconstruction in an execution subprocess."""
    output = io.BytesIO()
    dump_namespace_into(output, value, substitute=substitute)
    return output.getvalue()


def dump_namespace_into(
    stream: BinaryIO,
    value: object,
    *,
    substitute: Substitution | None = None,
    buffer_callback: BufferCallback | None = None,
) -> None:
    """Encode one value with the one namespace pickler into ``stream``.

    ``buffer_callback`` is pickle protocol 5's: a buffer it answers false for
    is written out of band and must be handed to the decoder in order.
    """
    _NamespacePickler(stream, substitute, buffer_callback).dump(value)


def dump_namespace_recording_memo(
    stream: BinaryIO,
    value: object,
    *,
    substitute: Substitution | None = None,
    buffer_callback: BufferCallback | None = None,
) -> NamespaceMemo:
    """Encode like ``dump_namespace_into`` and return what the pickler memoized.

    The memo maps the ``id()`` of every object the stream may name twice to
    its memo index and the object itself, which it keeps alive.
    """
    pickler = _NamespacePickler(stream, substitute, buffer_callback)
    pickler.dump(value)
    return pickler.memo.copy()


_MOVED_NAMESPACE_GLOBALS: Mapping[tuple[str, str], tuple[str, str]] = MappingProxyType(
    {
        (
            "perdura.kernel.context.code_run_state",
            "CodeDecisionRequest",
        ): (
            "perdura.kernel.context.code_run_primitives",
            "CodeDecisionRequest",
        ),
        (
            "perdura.kernel.context.code_run_state",
            "CodeRunStopPoint",
        ): (
            "perdura.kernel.context.code_run_primitives",
            "CodeRunStopPoint",
        ),
        (
            "perdura.kernel.context.code_run_state",
            "NeedsDecision",
        ): (
            "perdura.kernel.context.code_run_primitives",
            "NeedsDecision",
        ),
        (
            "perdura.infra.runtime.instance_cache",
            "CacheEntryLockTimeout",
        ): (
            "perdura.infra.runtime.cache_entry_lock",
            "CacheEntryLockTimeout",
        ),
        (
            "perdura.infra.runtime.instance_cache",
            "hold_existing_cache_entry",
        ): (
            "perdura.infra.runtime.cache_entry_lock",
            "hold_existing_cache_entry",
        ),
        (
            "perdura.infra.persistence.context.layout",
            "runtime_environment_root",
        ): (
            "perdura.abi.execution.workdir",
            "runtime_environment_root",
        ),
        (
            "perdura.infra.persistence.context.layout",
            "writable_media_inputs_root",
        ): (
            "perdura.abi.execution.workdir",
            "writable_media_inputs_root",
        ),
        (
            "perdura.abi.notice.agent_context",
            "AgentDataPlaneBufferOverLimitOmission",
        ): (
            "perdura.abi.notice.data_plane_observation",
            "AgentDataPlaneBufferOverLimitOmission",
        ),
        (
            "perdura.abi.notice.agent_context",
            "AgentDataPlaneFunction",
        ): (
            "perdura.abi.notice.data_plane_observation",
            "AgentDataPlaneFunction",
        ),
        (
            "perdura.abi.notice.agent_context",
            "AgentDataPlaneHandleObservation",
        ): (
            "perdura.abi.notice.data_plane_observation",
            "AgentDataPlaneHandleObservation",
        ),
        (
            "perdura.abi.notice.agent_context",
            "AgentDataPlaneHandleOperation",
        ): (
            "perdura.abi.notice.data_plane_observation",
            "AgentDataPlaneHandleOperation",
        ),
        (
            "perdura.abi.notice.agent_context",
            "AgentDataPlaneNamespaceObservation",
        ): (
            "perdura.abi.notice.data_plane_observation",
            "AgentDataPlaneNamespaceObservation",
        ),
        (
            "perdura.abi.notice.agent_context",
            "AgentDataPlaneUnserializableOmission",
        ): (
            "perdura.abi.notice.data_plane_observation",
            "AgentDataPlaneUnserializableOmission",
        ),
        (
            "perdura.abi.notice.agent_context",
            "AgentDataPlaneVariable",
        ): (
            "perdura.abi.notice.data_plane_observation",
            "AgentDataPlaneVariable",
        ),
        (
            "perdura.abi.notice.agent_context",
            "CheckpointOmissionKind",
        ): (
            "perdura.abi.notice.data_plane_observation",
            "CheckpointOmissionKind",
        ),
        (
            "perdura.abi.execution.context_operations",
            "ContextHostOperation",
        ): (
            "perdura.abi.execution.context_operation_names",
            "ContextHostOperation",
        ),
        (
            "perdura.abi.execution.run_owned_operations",
            "OperationOperation",
        ): (
            "perdura.abi.execution.operation_names",
            "OperationOperation",
        ),
        (
            "perdura.abi.plugin.permission",
            "PermissionLevel",
        ): (
            "perdura.abi.plugin.capability",
            "PermissionLevel",
        ),
        (
            "perdura.abi.plugin.permission",
            "FilesystemObjectExtent",
        ): (
            "perdura.abi.plugin.capability",
            "FilesystemObjectExtent",
        ),
        (
            "perdura.abi.tool.handle_ready",
            "HandleIdentityKind",
        ): (
            "perdura.abi.tool.handle_status",
            "HandleIdentityKind",
        ),
        (
            "perdura.abi.tool.catalog",
            "reachable_handle_specs",
        ): (
            "perdura.abi.tool.surface_reachability",
            "reachable_handle_specs",
        ),
        (
            "perdura.abi.tool.catalog",
            "absent_name_statement",
        ): (
            "perdura.abi.tool.surface_reachability",
            "absent_name_statement",
        ),
    }
)


def resolve_moved_namespace_global(module: str, name: str) -> tuple[str, str]:
    """Map an older persisted global ``(module, name)`` to its current home.

    Namespaces persisted by earlier builds (including v0.1.4 and base commits
    before lightweight sandbox module splits) name classes and functions by the
    module they lived in when pickled. Relocating here keeps those stores
    readable without keeping forwarding names or importing Host-only modules
    into the sandbox process.
    """

    return _MOVED_NAMESPACE_GLOBALS.get((module, name), (module, name))


class _NamespaceUnpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> object:
        resolved_module, resolved_name = resolve_moved_namespace_global(module, name)
        return super().find_class(resolved_module, resolved_name)


def load_namespace(data: bytes) -> object:
    """Decode a Python graph inside the execution subprocess only."""
    return _NamespaceUnpickler(io.BytesIO(data)).load()


KernelBindingPath = tuple[str, ...]
NamespaceReduction = (
    str
    | tuple[Callable[..., object], tuple[object, ...]]
    | tuple[Callable[..., object], tuple[object, ...], object]
    | tuple[
        Callable[..., object],
        tuple[object, ...],
        object,
        Iterator[object] | None,
    ]
    | tuple[
        Callable[..., object],
        tuple[object, ...],
        object,
        Iterator[object] | None,
        Iterator[object] | None,
    ]
)
# Reduces an object a dump encodes by reference, or None to encode it normally.
Substitution = Callable[[object], NamespaceReduction | None]
# Pickle protocol 5's buffer callback: a false answer keeps the buffer out of band.
BufferCallback = Callable[[PickleBuffer], bool]
# A pickler's memo: each memoized object's id, memo index and the object.
NamespaceMemo = dict[int, tuple[int, object]]


def resolve_kernel_binding(path: KernelBindingPath) -> object:
    """Rebind one kernel-owned callable against the loading process.

    Tool callables close over live subprocess resources, so the value graph
    records where such a binding came from instead of its closure, and this
    resolves it against whichever kernel layer is live on load. Stays importable
    at module scope so a payload names it by reference.
    """

    if not path:
        raise ValueError(
            "location=kernel.task.namespace_generation.resolve_kernel_binding; "
            "reason=kernel binding path must not be empty"
        )
    namespace = get_sandbox_ctx().namespace_ref
    if namespace is None:
        raise RuntimeError(
            "location=kernel.task.namespace_generation.resolve_kernel_binding; "
            f"reason=sandbox context carries no live namespace; path={path!r}"
        )
    kernel_ns = namespace._kernel_ns
    root_name = path[0]
    if root_name not in kernel_ns:
        raise NameError(
            "location=kernel.task.namespace_generation.resolve_kernel_binding; "
            f"reason=kernel layer has no binding named {root_name!r}; "
            f"path={path!r} available={sorted(kernel_ns)!r}"
        )
    resolved = kernel_ns[root_name]
    for attribute in path[1:]:
        if not hasattr(resolved, attribute):
            raise AttributeError(
                "location=kernel.task.namespace_generation."
                "resolve_kernel_binding; "
                f"reason=kernel binding {root_name!r} has no attribute "
                f"{attribute!r}; path={path!r}"
            )
        resolved = getattr(resolved, attribute)
    return resolved


class KernelBoundIdentity:
    """Mixin persisting a runtime-bound object as its kernel symbol.

    Invariant: subclasses wrap state closed over the live sandbox context, so
    only ``kernel_binding_path`` may cross a generation boundary.
    """

    kernel_binding_path: KernelBindingPath

    def __reduce__(self) -> tuple[object, tuple[KernelBindingPath]]:
        return (resolve_kernel_binding, (self.kernel_binding_path,))


class _NamespacePickler(cloudpickle.CloudPickler):
    """The one namespace encoder: any object ``substitute`` reduces
    (``namespace_value_graph``) by that reduction."""

    def __init__(
        self,
        file: BinaryIO,
        substitute: Substitution | None,
        buffer_callback: BufferCallback | None = None,
    ) -> None:
        super().__init__(file, protocol=5, buffer_callback=buffer_callback)
        self._substitute = substitute

    def reducer_override(self, obj: object) -> NamespaceReduction:
        substituted = None if self._substitute is None else self._substitute(obj)
        return super().reducer_override(obj) if substituted is None else substituted


@unique
class NamespaceGenerationAvailability(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"


@unique
class NamespaceValueGraphUnavailableReason(StrEnum):
    SERIALIZATION_FAILED = "serialization_failed"
    OVER_FILE_SIZE_LIMIT = "over_file_size_limit"
    TRANSPORT_FAILED = "transport_failed"
    MISSING = "missing"
    CORRUPT = "corrupt"
    RUNTIME_INCOMPATIBLE = "runtime_incompatible"


class HeldNamespaceBuffer(BaseModel):
    """An out-of-band buffer the store already holds, named by its digest.

    A generation names one where its buffer's bytes equal a buffer of the
    generation it continues; the store takes that file over instead of
    writing the bytes again.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    payload_size: Annotated[int, Field(ge=1)]
    sha256: NamespacePayloadChecksum


# One out-of-band buffer of a value graph: its bytes, or the digest of a held one.
NamespaceGraphBuffer = bytes | HeldNamespaceBuffer


class AvailableNamespaceValueGraph(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    state: NamespaceGenerationAvailability = NamespaceGenerationAvailability.AVAILABLE
    payload_size: Annotated[int, Field(ge=1)]
    checksum: NamespacePayloadChecksum
    payload: bytes
    # The skeleton's out-of-band buffers, in the order its stream names them.
    buffers: tuple[NamespaceGraphBuffer, ...] = ()

    @field_validator("payload")
    @classmethod
    def _require_payload(cls, value: bytes) -> bytes:
        if len(value) == 0:
            raise ValueError("AvailableNamespaceValueGraph.payload must be non-empty")
        return value

    @model_validator(mode="after")
    def _validate_integrity(self) -> Self:
        if self.payload_size != len(self.payload):
            raise ValueError(
                "AvailableNamespaceValueGraph payload size mismatch; "
                f"expected={self.payload_size} actual={len(self.payload)}"
            )
        actual_checksum = sha256(self.payload).hexdigest()
        if self.checksum != actual_checksum:
            raise ValueError(
                "AvailableNamespaceValueGraph payload checksum mismatch; "
                f"expected={self.checksum!r} actual={actual_checksum!r}"
            )
        return self


class NamespaceSizeContribution(BaseModel):
    """One top-level name and the bytes it contributed to what was refused."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    public_path: str = Field(min_length=1)
    size_bytes: int | None = Field(default=None, ge=0)


class UnavailableNamespaceValueGraph(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    state: NamespaceGenerationAvailability = NamespaceGenerationAvailability.UNAVAILABLE
    reason: NamespaceValueGraphUnavailableReason
    summary: str = Field(min_length=1)
    # The top-level names that made the value graph unavailable, largest first.
    contributors: tuple[NamespaceSizeContribution, ...] = ()
    # The file-size limit the refused object was over, when that is the reason.
    limit_bytes: int | None = Field(default=None, ge=0)


class NamespaceHandleBinding(BaseModel):
    """Durable public Handle identity independent from the value graph."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    public_path: str = Field(min_length=1)
    handle_type: str = Field(min_length=1)
    identity: tuple[tuple[str, JsonValue], ...]
    # The structural route to this Handle. Defaulted to empty and
    # backfilled from `public_path` below so every construction site that
    # predates this field -- every existing production call and test
    # fixture -- decodes unchanged.
    path: NamespacePath = ()

    @model_validator(mode="after")
    def _default_path_from_public_path(self) -> Self:
        if not self.path:
            object.__setattr__(self, "path", (self.public_path,))
        return self


class RestoredHandleBinding(BaseModel):
    """One Handle the host resolved for installation into a replaced runtime.

    ``data`` is the complete validated model payload: the declared identity plus
    whatever the owning authority repopulated. ``states`` is what that authority
    reports for each capability the Handle declares, never an assertion made by
    the restore path.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    public_path: str = Field(min_length=1)
    handle_type: str = Field(min_length=1)
    data: tuple[tuple[str, JsonValue], ...]
    states: HandleStates = HandleStates()
    # The structural route to reinstall this Handle at; defaulted
    # and backfilled exactly like `NamespaceHandleBinding.path` above.
    path: NamespacePath = ()

    @model_validator(mode="after")
    def _default_path_from_public_path(self) -> Self:
        if not self.path:
            object.__setattr__(self, "path", (self.public_path,))
        return self


class NamespaceRestorePayload(BaseModel):
    """Host to sandbox restore instruction for one replaced Python runtime.

    The sandbox installs exactly what this carries. Lifecycle dispatch and
    reconciliation happen on the host, which is the side that can read kernel
    state.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    value_graph: bytes | None = None
    value_graph_buffers: tuple[bytes, ...] = ()
    handles: tuple[RestoredHandleBinding, ...] = ()
    previous_functions: tuple[AgentDataPlaneFunction, ...] = ()
    # Seeds TaskExecutionNamespace._var_changed_step so `last_changed_step_id`
    # survives a runtime replacement (PROMPT-TAIL-008), the same carry
    # `previous_functions` already performs for Function provenance.
    previous_variables: tuple[AgentDataPlaneVariable, ...] = ()

    @model_validator(mode="after")
    def _require_unique_public_paths(self) -> Self:
        paths = tuple(handle.public_path for handle in self.handles)
        if len(paths) != len(set(paths)):
            raise ValueError(
                "NamespaceRestorePayload.handles requires unique public paths; "
                f"paths={paths!r}"
            )
        return self


class HandleStateAssignment(BaseModel):
    """States the host resolved for every bound Handle of one type and identity.

    Addressed by type and identity rather than by public path: two names bound
    to one Handle, a Handle inside a container and one the runtime binds are
    all the same object's references, and each carries the states.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    handle_type: str = Field(min_length=1)
    identity: JsonObject
    details: JsonObject | None = None
    states: HandleStates


class NamespaceGenerationManifest(BaseModel):
    """Canonical Step-anchored namespace generation fact."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_terminal_message_id: MessageId
    committed_command_id: CommandId
    value_graph: AvailableNamespaceValueGraph | UnavailableNamespaceValueGraph
    handle_bindings: tuple[NamespaceHandleBinding, ...]
    observation: AgentDataPlaneNamespaceObservation

    @model_validator(mode="after")
    def _require_unique_public_paths(self) -> Self:
        paths = tuple(binding.public_path for binding in self.handle_bindings)
        if len(paths) != len(set(paths)):
            raise ValueError(
                "NamespaceGenerationManifest.handle_bindings requires unique "
                f"public paths; paths={paths!r}"
            )
        return self


class NamespaceGenerationRef(BaseModel):
    """One immutable terminal-Step generation selected by committed Task state."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_terminal_message_id: MessageId
    manifest_sha256: NamespaceManifestChecksum


class NamespaceCodeRunOwner(BaseModel):
    """The committed claim whose CodeRun produced a namespace generation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim_id: MessageId


type NamespaceGenerationOwner = RunId | NamespaceCodeRunOwner


class NamespaceLineageEntry(BaseModel):
    """One generation and the committed execution that produced it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: RunId | None = Field(default=None, exclude_if=lambda value: value is None)
    step_id: StepId | None = Field(default=None, exclude_if=lambda value: value is None)
    code_run_claim_id: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    generation: NamespaceGenerationRef

    @model_validator(mode="after")
    def _require_producer(self) -> Self:
        if self.code_run_claim_id is None:
            if self.run_id is None or self.step_id is None:
                raise ValueError("A Step generation requires both its Run and Step")
        elif self.run_id is not None or self.step_id is not None:
            raise ValueError("A CodeRun generation requires only its own claim")
        return self

    @property
    def owner(self) -> NamespaceGenerationOwner:
        if self.code_run_claim_id is not None:
            return NamespaceCodeRunOwner(claim_id=self.code_run_claim_id)
        if self.run_id is None:
            raise ValueError("Namespace lineage has no generation owner")
        return self.run_id


class NamespaceGenerationCommit(BaseModel):
    """A generation and the Context head it replaced at terminal commit."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    generation: NamespaceGenerationRef
    predecessor: NamespaceLineageEntry | None


class NamespaceLaneDescriptor(BaseModel):
    """One optional immutable lane declared by a generation manifest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    filename: _NonEmptyText
    payload_size: Annotated[int, Field(ge=1)]
    sha256: NamespacePayloadChecksum


class NamespaceBufferDescriptor(BaseModel):
    """One out-of-band buffer of a value graph, stored as its own file."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ordinal: Annotated[int, Field(ge=0)]
    payload_size: Annotated[int, Field(ge=1)]
    sha256: NamespacePayloadChecksum


class NamespaceGenerationDiskManifest(BaseModel):
    """Self-describing mandatory JSON manifest published after every lane.

    ``value_graph_buffers`` lists the skeleton's out-of-band buffers in the
    order its stream names them; each is one file of the generation directory.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    format_id: str
    format_revision: int
    context_id: ContextId
    run_id: RunId | None = Field(default=None, exclude_if=lambda value: value is None)
    code_run_claim_id: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    step_terminal_message_id: MessageId
    committed_command_id: CommandId
    handles_filename: _NonEmptyText
    observation: NamespaceLaneDescriptor
    value_graph: NamespaceLaneDescriptor | None = None
    value_graph_buffers: tuple[NamespaceBufferDescriptor, ...] = ()
    value_graph_unavailable: UnavailableNamespaceValueGraph | None = None

    @property
    def owner(self) -> NamespaceGenerationOwner:
        if self.run_id is not None:
            return self.run_id
        if self.code_run_claim_id is not None:
            return NamespaceCodeRunOwner(claim_id=self.code_run_claim_id)
        raise ValueError("Namespace generation has no owner")

    @model_validator(mode="after")
    def _require_one_owner(self) -> Self:
        if (self.run_id is None) == (self.code_run_claim_id is None):
            raise ValueError("Namespace generation requires exactly one owner")
        return self

    @model_validator(mode="after")
    def _require_one_value_graph_representation(self) -> Self:
        if (self.value_graph is None) == (self.value_graph_unavailable is None):
            raise ValueError(
                "NamespaceGenerationDiskManifest requires exactly one value-graph "
                "lane or unavailable reason"
            )
        if self.value_graph is None and self.value_graph_buffers:
            raise ValueError(
                "NamespaceGenerationDiskManifest lists buffers without a value graph"
            )
        ordinals = tuple(buffer.ordinal for buffer in self.value_graph_buffers)
        if ordinals != tuple(range(len(ordinals))):
            raise ValueError(
                "NamespaceGenerationDiskManifest buffers must be numbered in order "
                f"from 0; ordinals={ordinals!r}"
            )
        return self


class NamespaceHandleRecord(BaseModel):
    """One independently validated JSONL Handle binding."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    binding: NamespaceHandleBinding


class NamespaceObservationRecord(BaseModel):
    """One JSON lane for one Agent-visible namespace observation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    observation: AgentDataPlaneNamespaceObservation


class NamespaceGenerationRead(BaseModel):
    """One coherent referenced generation after independent lane validation.

    ``buffer_digests`` are the digests of the value graph's buffers it read,
    which a later generation may name instead of writing them again.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    reference: NamespaceGenerationRef
    payload: bytes
    buffer_digests: tuple[NamespacePayloadChecksum, ...] = ()


class NamespaceGenerationPayload(BaseModel):
    """One self-contained generation: values/functions, Handles, observation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    availability: NamespaceGenerationAvailability
    unavailable: UnavailableNamespaceValueGraph | None = None
    value_graph: bytes | None = None
    # The value graph's out-of-band buffers, in the order its stream names
    # them. The sandbox hands each over as a segment of its own and the Host
    # fills them in, so a sandbox envelope carries none; one the store
    # already holds crosses as its digest. A read generation carries bytes.
    value_graph_buffers: tuple[NamespaceGraphBuffer, ...] = ()
    handle_bindings: tuple[NamespaceHandleBinding, ...] = ()
    observation: AgentDataPlaneNamespaceObservation

    @model_validator(mode="after")
    def _validate_availability(self) -> Self:
        if self.availability is NamespaceGenerationAvailability.AVAILABLE:
            if self.value_graph is None or len(self.value_graph) == 0:
                raise ValueError(
                    "NamespaceGenerationPayload.value_graph is required when "
                    "availability is available"
                )
            if self.unavailable is not None:
                raise ValueError(
                    "NamespaceGenerationPayload.unavailable must be absent "
                    "when availability is available"
                )
            return self
        if self.unavailable is None:
            raise ValueError(
                "NamespaceGenerationPayload.unavailable is required when "
                "availability is unavailable"
            )
        if self.value_graph is not None or self.value_graph_buffers:
            raise ValueError(
                "NamespaceGenerationPayload.value_graph must be absent when "
                "availability is unavailable"
            )
        return self


class NamespaceGenerationError(RuntimeError):
    """Base error for the namespace generation boundary."""


class NamespaceGenerationCorrupt(NamespaceGenerationError):
    """Stored bytes are not one valid current namespace generation envelope."""


class NamespaceGenerationWriteError(NamespaceGenerationError):
    """The filesystem could not atomically publish a namespace generation."""


class NamespaceGenerationBaseUnavailable(NamespaceGenerationWriteError):
    """A held buffer the generation names is not in the generation it continues.

    Nothing was published; the generation is written again with every buffer.
    """


class NamespaceGenerationStore(Protocol):
    """Durable generation port owned by the Host execution boundary."""

    def write_generation(
        self,
        context_id: ContextId,
        owner: NamespaceGenerationOwner,
        manifest: NamespaceGenerationManifest,
        *,
        base: NamespaceGenerationRef | None = None,
    ) -> NamespaceGenerationRef:
        """Publish ``manifest``; a held buffer is taken over from ``base``."""
        ...

    def read(
        self,
        context_id: ContextId,
        owner: NamespaceGenerationOwner,
        candidates: tuple[NamespaceGenerationRef, ...],
    ) -> NamespaceGenerationRead | None:
        """Return the newest usable referenced generation without directory scans."""
        ...


__all__ = [
    "NAMESPACE_GENERATION_FORMAT_ID",
    "NAMESPACE_GENERATION_FORMAT_REVISION",
    "AvailableNamespaceValueGraph",
    "BufferCallback",
    "HandleStateAssignment",
    "HeldNamespaceBuffer",
    "KernelBindingPath",
    "KernelBoundIdentity",
    "NamespaceBufferDescriptor",
    "NamespaceGenerationAvailability",
    "NamespaceGenerationBaseUnavailable",
    "NamespaceGenerationCorrupt",
    "NamespaceGenerationDiskManifest",
    "NamespaceGenerationError",
    "NamespaceGenerationManifest",
    "NamespaceGenerationPayload",
    "NamespaceGenerationRead",
    "NamespaceGenerationRef",
    "NamespaceGenerationStore",
    "NamespaceGenerationWriteError",
    "NamespaceGraphBuffer",
    "NamespaceHandleBinding",
    "NamespaceHandleRecord",
    "NamespaceLaneDescriptor",
    "NamespaceLineageEntry",
    "NamespaceManifestChecksum",
    "NamespaceMemo",
    "NamespaceObservationRecord",
    "NamespacePath",
    "NamespacePayloadChecksum",
    "NamespaceReduction",
    "NamespaceRestorePayload",
    "NamespaceSizeContribution",
    "NamespaceValueGraphUnavailableReason",
    "RestoredHandleBinding",
    "Substitution",
    "UnavailableNamespaceValueGraph",
    "dump_namespace_into",
    "dump_namespace_recording_memo",
    "render_namespace_path",
    "resolve_kernel_binding",
    "resolve_moved_namespace_global",
]
