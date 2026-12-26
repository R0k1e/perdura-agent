"""The index of stored bodies as rows.

Bytes are written before the fact that names them. The row says they are
committed: appending that fact puts it in the same transaction. A Context that
opens keeps the bytes a row names and discards the others. A named body stays
while its Context exists.
"""

from __future__ import annotations

from perdura.abi.plugin.resource import ResourceDigest
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.rows import (
    RESOURCE,
    VALUE,
    ContextTransaction,
)
from perdura.kernel.context.value_commands import (
    ADOPT_VALUES,
    VALUES_ADOPTED,
    AdoptValues,
    ValuesAdopted,
)
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import CommandName


def adopt_values(tx: ContextTransaction, data: AdoptValues) -> None:
    """Index the values a Context stored before facts named them by digest."""

    if data.context_id != tx.context.context_id:
        raise ContextCommandRefused("The command names another Context")
    fresh = tuple(
        value for value in data.values if tx.get(VALUE, *VALUE.identity(value)) is None
    )
    if not fresh:
        raise ContextCommandRefused("Every adopted value is already indexed")
    tx.put(*fresh)
    tx.fact(
        data.message_id,
        VALUES_ADOPTED,
        ValuesAdopted(context_id=data.context_id, values=fresh),
        at=data.occurred_at,
        source=data.source,
    )


def committed_digests(rows: RowReader) -> frozenset[ResourceDigest]:
    """Every body the Context committed; an opening discards the others."""

    # The identity of a value ends with its digest, so no body is read.
    return frozenset(
        ResourceDigest(identity[-1]) for identity in rows.identities(VALUE)
    ) | frozenset(row.digest for row in rows.all(RESOURCE))


VALUE_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    ADOPT_VALUES: row_command(AdoptValues, adopt_values),
}


__all__ = [
    "VALUE_COMMANDS",
    "adopt_values",
    "committed_digests",
]
