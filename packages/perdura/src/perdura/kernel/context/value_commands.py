"""Recording committed values in the Context value index.

A new value's bytes are put in the content-addressed store before the fact
that names it is decided; `record_message_values` indexes every value a
reduced fact names, so the entry commits with that fact. `context.adopt_values`
indexes the values a Context kept in its retired per-value directories, once,
when the Context first opens.
"""

from __future__ import annotations

from typing import Annotated

from perdura.abi.notice.message import (
    MessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.value_index import StoredValue
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict, Field

ADOPT_VALUES = CommandName("context.adopt_values")
VALUES_ADOPTED = parse_message_name("value.adopted")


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


__all__ = [
    "ADOPT_VALUES",
    "VALUES_ADOPTED",
    "AdoptValues",
    "ValuesAdopted",
]
