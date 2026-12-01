"""Shared deterministic communication command validation."""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import BaseModel


def runtime_message(
    *,
    message_id: MessageId,
    name: MessageName,
    occurred_at: OccurredAt,
    payload: BaseModel,
    caused_by: MessageId | None = None,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=message_id,
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:context:communication"),
            ),
            at=occurred_at,
            caused_by=caused_by,
        ),
        data=payload,
    )


def validated_batch(
    state: CommunicationState,
    messages: tuple[Message, ...],
) -> tuple[Message, ...]:
    reduced = state
    for message in messages:
        reduced = reduce_communication(reduced, message)
    return messages


def require_seed_count(
    *,
    location: str,
    expected: int,
    message_ids: tuple[MessageId, ...],
) -> None:
    if len(message_ids) != expected or len(set(message_ids)) != expected:
        raise ValueError(
            f"{location}: expected one unique MessageId per membership removal; "
            f"expected={expected} received={len(message_ids)} "
            f"message_ids={message_ids!r}"
        )


def validated_state(state: CommunicationState) -> CommunicationState:
    return require_closed_frozen_model_instance(
        state,
        model_type=CommunicationState,
        location="communication.commands.state",
    )


def validated_value[ValueT: BaseModel](
    value: BaseModel,
    value_type: type[ValueT],
) -> ValueT:
    return require_closed_frozen_model_instance(
        value,
        model_type=value_type,
        location=f"communication.commands.data model={value_type.__qualname__}",
    )
