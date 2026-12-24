"""Settle the upgraded inputs whose consumer has ended.

`build_inbox` writes every input live. Once the Context's partitions are
merged the store reads as one state. An input a released Run was given is
claimed by the Inference that Run became, as a native Inference claims its
own. The rule a running Context applies after each Message
(`settle_ended_inputs`) then moves the inputs whose consumer has ended to
their settled form, which the Context opens without.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from pathlib import Path

from perdura.abi.execution.run_inbox_delivery import (
    InputClaim,
    InputClaimKind,
    RunInboxDeliveryPhase,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.kernel.context.current_state import (
    CONTEXT_HISTORY_PARTITIONS,
    assemble_current_context_state,
)
from perdura.kernel.context.partitions.inbox import (
    CONTEXT_INBOX_ENTRY,
    CONTEXT_INBOX_SETTLED,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.inbox.models import InboxEntry, InboxState
from perdura.kernel.inbox.settling import settle_ended_inputs
from perdura.kernel.messaging.actor_current_state import record_ordinals
from perdura.primitive.identities import OperationId, RunId

from ..current_state_record import read_current_state_on
from ..partition_rewrite import reseal_partition_root
from ..record_payload import pack_record_payload
from .retired import captured_payload


def _claimed_by_inferences(state: ContextState) -> ContextState:
    """Claim each input a released Run was given for the Inference it became.

    A Run that read an input, or held it for its next prompt, claimed it; one
    it was only owed stays unclaimed, for the next Inference to read.
    """

    inference_of = {
        admission.origin.run_id: admission.origin.operation_id
        for admission in state.code_runs.admissions
        if admission.origin.run_id is not None
    }
    if not inference_of:
        return state
    inbox = state.inbox
    entries = tuple(_claimed(entry, inference_of) for entry in inbox.entries)
    settled = tuple(_claimed(entry, inference_of) for entry in inbox.settled)
    if entries == inbox.entries and settled == inbox.settled:
        return state
    return state.model_copy(
        update={
            "inbox": InboxState.model_construct(
                entries=entries,
                settled=settled,
                history_loaded=inbox.history_loaded,
                held_settled=inbox.held_settled,
            )
        }
    )


def _claimed(
    entry: InboxEntry, inference_of: Mapping[RunId, OperationId]
) -> InboxEntry:
    kept = tuple(
        delivery
        for delivery in entry.run_deliveries
        if delivery.run_id not in inference_of
    )
    claim = entry.claimed_by
    if (
        claim is not None
        and claim.kind is InputClaimKind.RUN
        and RunId(claim.consumer_id) in inference_of
    ):
        claim = _inference_claim(inference_of[RunId(claim.consumer_id)])
    elif claim is None:
        given = next(
            (
                delivery
                for delivery in entry.run_deliveries
                if delivery.run_id in inference_of
                and delivery.phase is not RunInboxDeliveryPhase.PENDING
            ),
            None,
        )
        if given is not None:
            claim = _inference_claim(inference_of[given.run_id])
    if claim == entry.claimed_by and kept == entry.run_deliveries:
        return entry
    return entry.model_copy(update={"claimed_by": claim, "run_deliveries": kept})


def _inference_claim(operation_id: OperationId) -> InputClaim:
    return InputClaim(kind=InputClaimKind.INFERENCE, consumer_id=str(operation_id))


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
    claimed = _claimed_by_inferences(state)
    settled = settle_ended_inputs(claimed).inbox
    if not settled.settled and claimed is state:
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
