"""The index of stored bodies as rows, and which bytes may be deleted.

Bytes are written before the fact that names them. The row says they are
committed: appending that fact puts it in the same transaction. A Context that
opens keeps the bytes a row names and discards the others.
"""

from __future__ import annotations

from perdura.abi.plugin.resource import ResourceDigest
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.rows import (
    CODE_RUN_CLAIM,
    CODE_RUN_SETTLEMENT,
    OPERATION,
    RESOURCE,
    VALUE,
    ContextTransaction,
    context_of,
)
from perdura.kernel.context.value_commands import (
    ADOPT_VALUES,
    VALUES_ADOPTED,
    AdoptValues,
    ValuesAdopted,
)
from perdura.kernel.context.value_index import StoredValue, ValueKind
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

    return frozenset(row.digest for row in rows.all(VALUE)) | frozenset(
        row.digest for row in rows.all(RESOURCE)
    )


def discardable_digests(rows: RowReader) -> frozenset[ResourceDigest] | None:
    """The bytes of Python values that nothing names now, or None for not yet.

    Code and unsettled calls write a value before the fact that names it, and
    a creation that waits for its activation still reads its prepared input.
    While one of them may do so nothing is deleted.

    A Python value is named by the CodeRun that returned it or by the code
    Handle that settled with it. Long text and result bodies are history and
    stay, and so do bytes they or a Resource share.
    """

    context = context_of(rows)
    if (
        (context.creation_requires_activation and context.creation_message_id is None)
        or rows.where(OPERATION, "open", "1")
        or rows.all(CODE_RUN_CLAIM)
    ):
        return None
    unnamed = {
        VALUE.key(value): value
        for value in rows.where(VALUE, "kind", ValueKind.PYTHON_VALUE.value)
        if isinstance(value, StoredValue) and not _is_named(rows, value)
    }
    return frozenset(
        value.digest
        for value in unnamed.values()
        if not rows.where(RESOURCE, "digest", str(value.digest))
        and all(
            VALUE.key(shared) in unnamed
            for shared in rows.where(VALUE, "digest", str(value.digest))
        )
    )


def _is_named(rows: RowReader, value: StoredValue) -> bool:
    identity = str(value.python_value_id)
    return bool(
        rows.where(CODE_RUN_SETTLEMENT, "value", identity)
        or rows.where(OPERATION, "value", identity)
    )


VALUE_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    ADOPT_VALUES: row_command(AdoptValues, adopt_values),
}


__all__ = [
    "VALUE_COMMANDS",
    "adopt_values",
    "committed_digests",
    "discardable_digests",
]
