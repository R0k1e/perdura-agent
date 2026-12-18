"""Revision 1 to 2: release settled-execution deliveries and prompt copies.

A Context store written before this revision holds two kinds of dead weight in
its current state. Executions that ended unread each kept a pending delivery
of every Message they carried, which a later execution reads through the
Message's first delivery instead; and every Step's prompt record held a full
copy of the prompt its request Message already stores in the immutable log.
This step releases the first and replaces the second with a log reference. The
log is untouched, and the rows it rewrites are checked against the same rules
the running Context applies when an execution ends (`release_ended_run_carries`)
and when a prompt is recorded (`referencing_payload`).
"""

from __future__ import annotations

import json
import sqlite3
from hashlib import sha256

from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.kernel.messaging.actor_current_state import (
    ActorStatePartitionDescriptor,
    actor_state_record_key,
    digest_partition_descriptors,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import LogPosition
from perdura.primitive.json import canonical_json

from .generation_upgrade import register_generation_migrator
from .payload_bytes import decode_payload_bytes
from .prompt_reference import is_prompt_reference, prompt_reference_payload

_DELIVERY = ActorStatePartition.CONTEXT_RUN_INBOX_DELIVERY.value
_PROMPT = ActorStatePartition.CONTEXT_STEP_PROMPT.value
_RUN = ActorStatePartition.CONTEXT_RUN.value
_STEP = ActorStatePartition.CONTEXT_STEP.value
_INPUT = ActorStatePartition.CONTEXT_CONVERSATION_INPUT.value
_UPDATE_BATCH = 10_000


@register_generation_migrator(from_generation=1, to_generation=2)
def release_settled_input_and_prompt_copies(connection: sqlite3.Connection) -> None:
    scope = connection.execute(
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if scope is not None and scope[0] == "context":
        _reference_prompts(connection)
        _release_ended_run_carries(connection)
    connection.execute("PRAGMA user_version = 2")


def _reference_prompts(connection: sqlite3.Connection) -> None:
    held = {
        key: digest
        for key, digest, payload in connection.execute(
            "SELECT record_key, payload_sha256, substr(payload_json, 1, 20) "
            "FROM actor_state_record WHERE partition = ?",
            (_PROMPT,),
        )
        if not is_prompt_reference(payload)
    }
    if not held:
        return
    updates: list[tuple[str, str, str]] = []
    requests = connection.execute(
        "SELECT seq, data_json FROM message_log WHERE name = 'syscall.requested' "
        "ORDER BY seq"
    )
    for seq, frame in requests:
        payload = json.loads(decode_payload_bytes(frame))
        prompt = payload.get("prompt") if isinstance(payload, dict) else None
        if not isinstance(prompt, dict):
            continue
        key = actor_state_record_key(str(prompt.get("step_id")))
        digest = held.get(key)
        if digest is None:
            continue
        body = canonical_json(prompt)
        if sha256(body.encode("utf-8")).hexdigest() != digest:
            continue
        reference = prompt_reference_payload(seq, digest)
        updates.append((reference, sha256(reference.encode("utf-8")).hexdigest(), key))
    connection.executemany(
        "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ? "
        "WHERE partition = ? AND record_key = ?",
        [(payload, digest, _PROMPT, key) for payload, digest, key in updates],
    )


def _release_ended_run_carries(connection: sqlite3.Connection) -> None:
    settled_values = {phase.value for phase in SETTLED_RUN_PHASES}
    settled_runs = {
        run_id
        for run_id, phase in connection.execute(
            "SELECT json_extract(payload_json, '$.invocation.run_id'), "
            "json_extract(payload_json, '$.phase') "
            "FROM actor_state_record WHERE partition = ?",
            (_RUN,),
        )
        if phase in settled_values
    }
    channel_inputs = {
        message_id
        for (message_id,) in connection.execute(
            "SELECT json_extract(payload_json, '$.message_id') "
            "FROM actor_state_record WHERE partition = ? "
            "AND json_extract(payload_json, '$.channel_id') IS NOT NULL",
            (_INPUT,),
        )
    }
    listed: set[tuple[str, str]] = set()
    for run_id, message_ids in connection.execute(
        "SELECT json_extract(payload_json, '$.run_id'), "
        "json_extract(payload_json, '$.inbox_message_ids') "
        "FROM actor_state_record WHERE partition = ?",
        (_STEP,),
    ):
        listed.update((run_id, message_id) for message_id in json.loads(message_ids))
    seen: set[str] = set()
    kept: list[str] = []
    released: list[str] = []
    rows = connection.execute(
        "SELECT record_key, payload_json FROM actor_state_record "
        "WHERE partition = ? ORDER BY ordinal",
        (_DELIVERY,),
    ).fetchall()
    for key, payload_json in rows:
        delivery = json.loads(payload_json)
        message_id = delivery["message_id"]
        run_id = delivery["run_id"]
        first = message_id not in seen
        seen.add(message_id)
        if (
            not first
            and delivery.get("phase", RunInboxDeliveryPhase.PENDING.value)
            == RunInboxDeliveryPhase.PENDING.value
            and run_id in settled_runs
            and message_id not in channel_inputs
            and (run_id, message_id) not in listed
        ):
            released.append(key)
        else:
            kept.append(key)
    if not released:
        return
    connection.executemany(
        "DELETE FROM actor_state_record WHERE partition = ? AND record_key = ?",
        ((_DELIVERY, key) for key in released),
    )
    # Ordinals stay a gapless sequence: only rows after the first release move.
    first_moved = len(kept)
    released_keys = set(released)
    for ordinal, (key, _) in enumerate(rows):
        if key in released_keys:
            first_moved = ordinal
            break
    moved = [
        (new_ordinal, key)
        for new_ordinal, key in enumerate(kept)
        if new_ordinal >= first_moved
    ]
    for start in range(0, len(moved), _UPDATE_BATCH):
        connection.executemany(
            "UPDATE actor_state_record SET ordinal = ? "
            "WHERE partition = ? AND record_key = ?",
            [
                (ordinal, _DELIVERY, key)
                for ordinal, key in moved[start : start + _UPDATE_BATCH]
            ],
        )
    position = connection.execute(
        "SELECT position FROM actor_state_root WHERE singleton = 1"
    ).fetchone()[0]
    connection.execute(
        "UPDATE actor_state_partition SET record_count = ?, "
        "last_changed_position = ? WHERE partition = ?",
        (len(kept), position, _DELIVERY),
    )
    descriptors = tuple(
        ActorStatePartitionDescriptor(
            partition=ActorStatePartition(partition),
            record_count=count,
            last_changed_position=LogPosition(changed),
        )
        for partition, count, changed in connection.execute(
            "SELECT partition, record_count, last_changed_position "
            "FROM actor_state_partition ORDER BY partition"
        )
    )
    connection.execute(
        "UPDATE actor_state_root SET root_sha256 = ? WHERE singleton = 1",
        (str(digest_partition_descriptors(descriptors)),),
    )


__all__ = ["release_settled_input_and_prompt_copies"]
