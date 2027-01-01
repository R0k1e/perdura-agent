"""The index of the bodies a Context committed to its content-addressed store.

One store under the Context root holds Resource bytes, result bodies, Python
value graphs and long text. The index names every committed body that is not a
Resource (a Resource has its own record) with what kind of body it is, so a
Context opening knows which stored bytes are committed. An indexed body stays
while the Context exists: the store cannot tell a value nobody can still ask
for from one whose reader is not recorded, as in a released store.

An entry is recorded in the commit of the fact that first names its body, so
bytes are written first and become committed with that fact.
"""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Literal

from perdura.abi.execution.long_text import (
    LONG_TEXT_KEY,
    LongTextMarker,
    parse_long_text_marker,
)
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.abi.plugin.resource import ResourceDigest
from perdura.kernel.operation.result_storage import HistoryBlob
from perdura.kernel.resource.models import ByteCount
from pydantic import BaseModel, ConfigDict, Field

_SHA256 = r"^[0-9a-f]{64}$"
RESULT_BODY_KEY = "result_body"
VALUE_KEY = "value"
_REF_FIELDS = frozenset({"python_value_id", "digest"})


@unique
class ValueKind(StrEnum):
    RESULT_BODY = "result_body"
    PYTHON_VALUE = "python_value"
    LONG_TEXT = "long_text"


class ResultBodyValue(BaseModel):
    """The out-of-line body of one large syscall result."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[ValueKind.RESULT_BODY] = ValueKind.RESULT_BODY
    digest: ResourceDigest = Field(pattern=_SHA256)
    size: ByteCount

    @classmethod
    def of(cls, blob: HistoryBlob) -> ResultBodyValue:
        return cls(digest=blob.sha256, size=blob.size)


type StoredValueKind = Literal[ValueKind.PYTHON_VALUE, ValueKind.LONG_TEXT]


class StoredValue(BaseModel):
    """A Python value graph or a long text body, named by its producer's slot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[ValueKind.PYTHON_VALUE, ValueKind.LONG_TEXT]
    python_value_id: PythonValueId
    digest: ResourceDigest = Field(pattern=_SHA256)

    @property
    def ref(self) -> PythonValueRef:
        return PythonValueRef(python_value_id=self.python_value_id, digest=self.digest)


ContextValue = Annotated[ResultBodyValue | StoredValue, Field(discriminator="kind")]


def value_identity(entry: ContextValue) -> tuple[str, ...]:
    """What makes an indexed body one entry: its kind of body and its digest."""

    if isinstance(entry, ResultBodyValue):
        return RESULT_BODY_KEY, str(entry.digest)
    return VALUE_KEY, str(entry.python_value_id), str(entry.digest)


def message_values(data: object) -> tuple[StoredValue, ...]:
    """The values with a digest that one fact names, first-seen order.

    A long-text marker names a long text body; any other reference names a
    Python value. A reference without a digest was recorded before values
    were content-addressed and is indexed by adoption instead.
    """

    found: list[StoredValue] = []

    def _add(reference: PythonValueRef, kind: StoredValueKind) -> None:
        if reference.digest is not None:
            found.append(
                StoredValue(
                    kind=kind,
                    python_value_id=reference.python_value_id,
                    digest=reference.digest,
                )
            )

    def _walk(item: object) -> None:
        if isinstance(item, (str, int, float, bool)) or item is None:
            return
        if isinstance(item, LongTextMarker):
            _add(item.long_text.ref, ValueKind.LONG_TEXT)
            return
        if isinstance(item, PythonValueRef):
            _add(item, ValueKind.PYTHON_VALUE)
            return
        if isinstance(item, BaseModel):
            for name in type(item).model_fields:
                _walk(getattr(item, name))
            return
        if isinstance(item, dict):
            if LONG_TEXT_KEY in item:
                marker = parse_long_text_marker(item)
                if marker is not None:
                    _add(marker.long_text.ref, ValueKind.LONG_TEXT)
                    return
            if frozenset(item) == _REF_FIELDS:
                _add(PythonValueRef.model_validate(item), ValueKind.PYTHON_VALUE)
                return
            for nested in item.values():
                _walk(nested)
            return
        if isinstance(item, (list, tuple, frozenset, set)):
            for nested in item:
                _walk(nested)

    _walk(data)
    return tuple(found)


__all__ = [
    "RESULT_BODY_KEY",
    "VALUE_KEY",
    "ContextValue",
    "ResultBodyValue",
    "StoredValue",
    "StoredValueKind",
    "ValueKind",
    "message_values",
    "value_identity",
]
