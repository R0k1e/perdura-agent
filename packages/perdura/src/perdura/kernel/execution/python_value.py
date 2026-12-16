"""Durable identity and port for opaque Python value graphs."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, NewType, Protocol

from perdura.abi.execution.python_value import (
    HandleResultRef,
    PythonValueId,
    PythonValueRef,
)
from perdura.abi.json import JsonObject
from perdura.primitive.identities import OccurredAt, OperationId
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)

_Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
PythonValueChecksum = NewType("PythonValueChecksum", _Sha256Hex)
PythonValueProducerId = NewType("PythonValueProducerId", str)
PYTHON_VALUE_FORMAT_ID = "perdura.python-value"
PYTHON_VALUE_FORMAT_REVISION = 1


class PythonValueGraph(BaseModel):
    """Opaque executable bytes reconstructed only in the receiving sandbox."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        ser_json_bytes="base64",
        val_json_bytes="base64",
    )

    payload: Annotated[bytes, Field(min_length=1)]


class EventActionArguments(BaseModel):
    """Opaque static input paired with non-executable firing facts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    static_arguments: PythonValueGraph
    event: JsonObject


class ReturnedHandleTransfer(BaseModel):
    """Host-validated identity reconstructed by the importing sandbox."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    reference: HandleResultRef
    source_operation_id: OperationId | None = None


@unique
class PythonValueEncoding(StrEnum):
    """How one repository object's bytes are encoded.

    LARGE-VALUE-004 (a-large-durable-value-is-stored-once). This store began as
    a cloudpickle value-graph store and gained a second encoding so a durable
    body too large to inline can live here rather than in a Message row and a
    state row at once. The store keeps its name and, more importantly, its
    `PYTHON_VALUE_FORMAT_ID`: that string is material to `_python_value_id`
    and is written into every manifest, so renaming it would re-identify every
    object an existing Job already holds. A rename of the Python symbols alone
    would leave the durable name saying one thing and the code another, which
    is the exact mismatch this line of work exists to remove.
    """

    CLOUDPICKLE_VALUE_GRAPH = "cloudpickle_value_graph"
    UTF8_TEXT = "utf8_text"


@unique
class PythonValueProducerKind(StrEnum):
    CONTEXT = "context"
    OPERATION = "operation"
    EVENT = "event"
    STEP = "step"
    TEXT_CONTENT = "text_content"
    CODE_RUN = "code_run"


@unique
class PythonValueSlot(StrEnum):
    CONTEXT_ARGUMENTS = "context_arguments"
    CONTEXT_CREATION_INPUT = "context_creation_input"
    CONTEXT_RETURN_CONTRACT = "context_return_contract"
    CONTEXT_RETURN_VALUE = "context_return_value"
    CODE_ARGUMENTS = "code_arguments"
    CODE_RETURN_VALUE = "code_return_value"
    EVENT_CODE_ARGUMENTS = "event_code_arguments"
    STEP_RETURN_VALUE = "step_return_value"
    STEP_TEXT_OUTPUT = "step_text_output"
    LONG_TEXT = "long_text"


class PythonValueProducer(BaseModel):
    """One Task or Operation that owns a value graph."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: PythonValueProducerKind
    producer_id: PythonValueProducerId

    @field_validator("producer_id")
    @classmethod
    def _require_producer_id(
        cls,
        value: PythonValueProducerId,
    ) -> PythonValueProducerId:
        normalized = str(value).strip()
        if normalized == "":
            raise ValueError(
                "PythonValueProducer.producer_id: expected a non-empty identity"
            )
        return PythonValueProducerId(normalized)


class PythonValueManifest(BaseModel):
    """Integrity metadata for one immutable repository object."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    format_id: str
    format_revision: Annotated[int, Field(ge=1)]
    python_value_id: PythonValueId
    encoding: PythonValueEncoding
    byte_size: Annotated[int, Field(ge=1)]
    checksum: PythonValueChecksum
    producer: PythonValueProducer
    slot: PythonValueSlot
    created_at: OccurredAt


class PythonValueError(RuntimeError):
    """Base error for the opaque Python value boundary."""

    def __init__(
        self,
        message: str,
        *,
        python_value_id: PythonValueId | None = None,
    ) -> None:
        super().__init__(message)
        self.python_value_id = python_value_id


class PythonValueNotTransferable(PythonValueError):
    """A runtime Python object cannot cross the value-graph boundary."""


class PythonValueUnavailable(PythonValueError):
    """A referenced value graph is absent."""


class PythonValueCorrupt(PythonValueError):
    """A referenced value graph fails integrity validation."""


class PythonValueIdentityConflict(PythonValueError):
    """One immutable producer slot was assigned different bytes."""


class PythonValueRepository(Protocol):
    """Job-scoped authority for immutable Python value graphs."""

    def write(
        self,
        value: object,
        *,
        producer: PythonValueProducer,
        slot: PythonValueSlot,
        created_at: OccurredAt,
    ) -> PythonValueRef: ...

    def write_text(
        self,
        text: str,
        *,
        producer: PythonValueProducer,
        slot: PythonValueSlot,
        created_at: OccurredAt,
    ) -> PythonValueRef: ...

    def read(self, reference: PythonValueRef) -> PythonValueGraph: ...

    def read_text(self, reference: PythonValueRef) -> str: ...

    def prune(
        self,
        retained: frozenset[PythonValueRef],
    ) -> tuple[PythonValueId, ...]: ...


__all__ = [
    "PYTHON_VALUE_FORMAT_ID",
    "PYTHON_VALUE_FORMAT_REVISION",
    "EventActionArguments",
    "PythonValueChecksum",
    "PythonValueCorrupt",
    "PythonValueEncoding",
    "PythonValueError",
    "PythonValueGraph",
    "PythonValueIdentityConflict",
    "PythonValueManifest",
    "PythonValueNotTransferable",
    "PythonValueProducer",
    "PythonValueProducerId",
    "PythonValueProducerKind",
    "PythonValueRepository",
    "PythonValueSlot",
    "PythonValueUnavailable",
    "ReturnedHandleTransfer",
]
