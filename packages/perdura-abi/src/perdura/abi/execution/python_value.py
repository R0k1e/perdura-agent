"""Cross-process contracts for durable Python value graphs."""

from __future__ import annotations

from typing import Annotated, NewType

from perdura.abi.notice.message import ExternalProtocolData
from perdura.primitive.identities import ContextId, RunId
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
    model_validator,
)

_Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
PythonValueId = NewType("PythonValueId", _Sha256Hex)


class PythonValueRef(BaseModel):
    """Opaque durable identity stored by canonical state and Messages.

    `python_value_id` names the producer's slot, so a replayed write keeps its
    identity. `digest` names the bytes in the Context's content-addressed
    store; every new reference carries it. A reference recorded before the
    store held values has none and is read through the Context value index.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    python_value_id: PythonValueId
    digest: _Sha256Hex | None = Field(
        default=None, exclude_if=lambda digest: digest is None
    )


class PythonValueTransfer(BaseModel):
    """Ephemeral shared-memory transfer consumed before durable admission."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    shared_memory_uid: Annotated[str, Field(min_length=1)]


class HandleIdentityField(BaseModel):
    """One immutable generic Handle identity field."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: Annotated[str, Field(min_length=1)]
    value: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="execution.handle_result.identity"),
    ]


class HandleResultRef(BaseModel):
    """Durable Handle identity and optional exact Run owner."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    handle_type: Annotated[str, Field(min_length=1)]
    identity: tuple[HandleIdentityField, ...]
    owner_context_id: ContextId | None = None
    owner_run_id: RunId | None = None

    @model_validator(mode="after")
    def _require_complete_owner(self) -> HandleResultRef:
        if (self.owner_context_id is None) != (self.owner_run_id is None):
            raise ValueError(
                "HandleResultRef owner Context and Run identities must be present together"
            )
        return self

    @field_validator("identity")
    @classmethod
    def _canonical_identity(
        cls,
        value: tuple[HandleIdentityField, ...],
    ) -> tuple[HandleIdentityField, ...]:
        field_names = tuple(field.name for field in value)
        if len(field_names) != len(frozenset(field_names)):
            raise ValueError(
                "HandleResultRef.identity: field names must be unique; "
                f"field_names={field_names!r}"
            )
        return tuple(sorted(value, key=lambda item: item.name))


type PythonResultRef = PythonValueRef | HandleResultRef


__all__ = [
    "HandleIdentityField",
    "HandleResultRef",
    "PythonResultRef",
    "PythonValueId",
    "PythonValueRef",
    "PythonValueTransfer",
]
