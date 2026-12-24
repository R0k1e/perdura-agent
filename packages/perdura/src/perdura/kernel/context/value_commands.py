"""Recording committed values in the Context value index.

A new value's bytes are put in the content-addressed store before the fact
that names it is decided; `record_message_values` indexes every value a
reduced fact names, so the entry commits with that fact. `context.adopt_values`
indexes the values a Context kept in its retired per-value directories, once,
when the Context first opens.
"""

from __future__ import annotations

from typing import Annotated

from perdura.abi.execution.long_text import (
    LONG_TEXT_KEY,
    LongTextMarker,
    parse_long_text_marker,
)
from perdura.abi.execution.python_value import PythonValueRef
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    MessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.value_index import StoredValue, StoredValueKind, ValueKind
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field

ADOPT_VALUES = CommandName("context.adopt_values")
VALUES_ADOPTED = parse_message_name("value.adopted")
_REF_FIELDS = frozenset({"python_value_id", "digest"})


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


def record_message_values(context: ContextState, message: Message) -> ContextState:
    """Index the values one reduced fact names, in that fact's commit."""

    found = message_values(message.data)
    if not found:
        return context
    index = context.value_index.with_entries(found)
    if index is context.value_index:
        return context
    return context.model_copy(update={"value_index": index})


class AdoptValues(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    values: Annotated[tuple[StoredValue, ...], Field(min_length=1)]
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class ValuesAdopted(BaseModel):
    """Values a Context kept before they were content-addressed, now indexed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    values: Annotated[tuple[StoredValue, ...], Field(min_length=1)]


def _state(value: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        value, model_type=ContextState, location="context.values.state"
    )


def _request(value: BaseModel) -> AdoptValues:
    return require_closed_frozen_model_instance(
        value, model_type=AdoptValues, location="context.values.input"
    )


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    return _request(data).context_id == _state(state).record.context_id


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    request, owner = _request(data), _state(state)
    fresh = tuple(
        value for value in request.values if not owner.value_index.holds(value)
    )
    if not fresh:
        raise ContextCommandRefused("Every adopted value is already indexed")
    return (
        Message(
            meta=MessageMeta(
                id=request.message_id,
                name=VALUES_ADOPTED,
                source=request.source,
                at=request.occurred_at,
            ),
            data=ValuesAdopted(context_id=request.context_id, values=fresh),
        ),
    )


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    if message.meta.name != VALUES_ADOPTED:
        raise ValueError("Value adoption reducer received another fact")
    fact = require_closed_frozen_model_instance(
        message.data, model_type=ValuesAdopted, location="context.values.fact"
    )
    owner = _state(state)
    if fact.context_id != owner.record.context_id:
        raise ValueError("Adopted values belong to another Context")
    return owner.model_copy(
        update={"value_index": owner.value_index.with_entries(fact.values)}
    )


def value_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=ADOPT_VALUES,
            actor_scope=ActorScope.CONTEXT,
            input_model=AdoptValues,
            fingerprint_projector=default_fingerprint_projector(AdoptValues),
            authorizer=_authorize,
            decision=_decide,
            emitted_message_names=(VALUES_ADOPTED,),
        ),
    )


def value_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=VALUES_ADOPTED,
            scope=MessageScope.CONTEXT,
            payload=ValuesAdopted,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        ),
    )


__all__ = [
    "ADOPT_VALUES",
    "VALUES_ADOPTED",
    "AdoptValues",
    "ValuesAdopted",
    "message_values",
    "record_message_values",
    "value_command_definitions",
    "value_message_definitions",
]
