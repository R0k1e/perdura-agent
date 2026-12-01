"""Cross-process contracts for durable Python value graphs."""

from __future__ import annotations

from typing import Annotated, NewType, TypeGuard, get_origin

from perdura.abi.notice.message import ExternalProtocolData
from perdura.primitive.identities import ContextId, RunId
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    TypeAdapter,
    field_validator,
    model_validator,
)

_Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
PythonValueId = NewType("PythonValueId", _Sha256Hex)


class PythonValueRef(BaseModel):
    """Opaque durable identity stored by canonical state and Messages."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    python_value_id: PythonValueId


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
type PythonReturnContract = type[object] | TypeAdapter[object]


def _is_return_adapter(value: object) -> TypeGuard[TypeAdapter[object]]:
    # Admission only reads the adapter's validator: every validated output is
    # a Python object, independent of the adapter's narrower output parameter.
    return isinstance(value, TypeAdapter)


def require_python_return_contract(value: object) -> PythonReturnContract:
    if isinstance(value, type):
        return value
    if _is_return_adapter(value):
        return value
    if get_origin(value) is not None:
        return TypeAdapter(value)
    raise TypeError(
        "require_python_return_contract: expected a Python type or Pydantic "
        f"TypeAdapter; actual_type={type(value).__qualname__!r}"
    )


def validate_python_return(
    value: object,
    contract: PythonReturnContract | None,
) -> object:
    if contract is None:
        return value
    admitted = require_python_return_contract(contract)
    if isinstance(admitted, TypeAdapter):
        return admitted.validate_python(value)
    return TypeAdapter(admitted).validate_python(value)


__all__ = [
    "HandleIdentityField",
    "HandleResultRef",
    "PythonResultRef",
    "PythonReturnContract",
    "PythonValueId",
    "PythonValueRef",
    "PythonValueTransfer",
    "require_python_return_contract",
    "validate_python_return",
]
