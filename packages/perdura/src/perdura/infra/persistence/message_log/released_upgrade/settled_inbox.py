"""Settle the upgraded inputs whose consumer has ended.

`build_inbox` writes every input live. Once the Context's partitions are
merged the store reads as one state, and the rule a running Context applies
after each Message (`settle_ended_inputs`) moves the inputs whose consumer
has ended to their settled form, which the Context opens without.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from perdura.abi.notice.message_definition import MessageScope
from perdura.kernel.context.current_state import (
    CONTEXT_HISTORY_PARTITIONS,
    assemble_current_context_state,
)
from perdura.kernel.context.partitions.inbox import (
    CONTEXT_INBOX_ENTRY,
    CONTEXT_INBOX_SETTLED,
)
from perdura.kernel.inbox.settling import settle_ended_inputs
from perdura.kernel.messaging.actor_current_state import record_ordinals

from ..current_state_record import read_current_state_on
from ..partition_rewrite import reseal_partition_root
from ..record_payload import pack_record_payload
from .retired import captured_payload


def settle_inbox(connection: sqlite3.Connection) -> None:
    root = connection.execute(
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is None or root[0] != "context":
        return
    reseal_partition_root(connection)
    state = assemble_current_context_state(
        # What a Context opens with, without result bodies: they live beside
        # the canonical store, which an upgraded copy need not sit next to,
        # and settling an input reads none.
        read_current_state_on(
            connection,
            path=Path(),
            scope=MessageScope.CONTEXT,
            omitted_partitions=CONTEXT_HISTORY_PARTITIONS,
            result_bodies=False,
        )
    )
    settled = settle_ended_inputs(state).inbox
    if not settled.settled:
        return
    partition = CONTEXT_INBOX_ENTRY.partition.value
    changed = {
        str(key): int(position)
        for key, position in connection.execute(
            "SELECT record_key, last_changed_position FROM actor_state_record "
            "WHERE partition = ?",
            (partition,),
        )
    }
    rows = []
    for contract, entries in (
        (CONTEXT_INBOX_SETTLED, settled.settled),
        (CONTEXT_INBOX_ENTRY, settled.entries),
    ):
        for entry in entries:
            text, digest = captured_payload(entry)
            key = str(contract.segment((entry,)).key_at(0))
            rows.append(
                (
                    partition,
                    key,
                    len(rows),
                    pack_record_payload(text),
                    digest,
                    # A record keeps when it last changed, live or settled.
                    changed.get(
                        key,
                        changed.get(
                            str(CONTEXT_INBOX_ENTRY.key(str(entry.message_id)))
                        ),
                    ),
                )
            )
    ordinals = record_ordinals(CONTEXT_INBOX_ENTRY.partition, (row[1] for row in rows))
    rows = [
        (row[0], row[1], ordinal, *row[3:])
        for row, ordinal in zip(rows, ordinals, strict=True)
    ]
    connection.execute(
        "DELETE FROM actor_state_record WHERE partition = ?", (partition,)
    )
    connection.executemany(
        "INSERT INTO actor_state_record (partition, record_key, ordinal, "
        "payload_json, payload_sha256, last_changed_position) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    connection.execute(
        "UPDATE actor_state_partition SET record_count = ? WHERE partition = ?",
        (len(rows), partition),
    )
    reseal_partition_root(connection)


__all__ = ["settle_inbox"]
