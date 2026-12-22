"""Derive historical native Inference authority from actual retained requests."""

from __future__ import annotations

import json
import sqlite3
from hashlib import sha256

from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.current_state_contracts import (
    CONTEXT_INFERENCE_ADMISSION,
    CONTEXT_RUN,
    CONTEXT_RUN_CONFIGURATION,
    CONTEXT_RUN_CONFIGURATION_PART,
)
from perdura.kernel.context.inference_admission import (
    historical_admission_record,
    retained_lifecycle,
)
from perdura.kernel.context.inference_prompt_record import INFERENCE_PROMPT_RECORDED
from perdura.kernel.context.message_migrations import CONTEXT_MESSAGE_MIGRATIONS
from perdura.kernel.context.messages import RUN_ADMITTED
from perdura.kernel.context.metadata_commands import (
    CONTEXT_METADATA_CHANGED,
    ContextMetadataChanged,
)
from perdura.kernel.messaging.actor_current_state import (
    ActorStatePartitionDescriptor,
    actor_state_record_key,
    digest_partition_descriptors,
    parse_actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.json_codec import canonical_model_json
from perdura.kernel.run.configuration_parts import (
    RunConfigurationPart,
    StoredRunConfiguration,
)
from perdura.kernel.run.configuration_storage import StoredRun, StoredRunMessage
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SchemaVersion,
)

from .generation_upgrade import register_generation_migrator
from .payload_bytes import decode_payload_bytes
from .record_payload import pack_record_payload, unpack_record_payload

_RUN_CHANGES = {"run.cancel_requested", "run.failed", "run.pause_requested"}


def _original(run: StoredRun, runs: dict[RunId, StoredRun]) -> RunInvocation | None:
    invocation = run.invocation
    seen: set[RunId] = {invocation.run_id}
    while invocation.recovery_of is not None:
        previous = invocation.recovery_of
        ancestor = runs.get(previous)
        if previous in seen or ancestor is None:
            return None
        seen.add(previous)
        invocation = ancestor.invocation
    return invocation


def _interaction_mode(
    connection: sqlite3.Connection, digest: str
) -> RunInteractionMode | None:
    row = connection.execute(
        "SELECT payload_json FROM actor_state_record WHERE partition = ? AND record_key = ?",
        (
            CONTEXT_RUN_CONFIGURATION.partition.value,
            str(actor_state_record_key(digest)),
        ),
    ).fetchone()
    if row is None:
        return None
    stored = StoredRunConfiguration.model_validate_json(unpack_record_payload(row[0]))
    values = {}
    for part_digest in stored.parts.values():
        part = connection.execute(
            "SELECT payload_json FROM actor_state_record WHERE partition = ? AND record_key = ?",
            (
                CONTEXT_RUN_CONFIGURATION_PART.partition.value,
                str(actor_state_record_key(part_digest)),
            ),
        ).fetchone()
        if part is None:
            return None
        value = RunConfigurationPart.model_validate_json(unpack_record_payload(part[0]))
        if value.sha256 != part_digest:
            return None
        values[part_digest] = value.value
    try:
        configuration = stored.hydrate(values.__getitem__)
    except (ValueError, KeyError):
        return None
    return configuration.settings.interaction_mode or RunInteractionMode.INTERACTIVE


def _retained_admissions(
    connection: sqlite3.Connection, through: int, existing: set[str]
) -> tuple[InferenceAdmission, ...]:
    # A partial log has no reliable initial goal revision or complete source
    # admission chain. Its existing historical records remain readable.
    count, first, last = connection.execute(
        "SELECT count(*), min(seq), max(seq) FROM message_log WHERE seq <= ?",
        (through,),
    ).fetchone()
    if first != 1 or last != through or count != through:
        return ()
    names = (
        str(RUN_ADMITTED),
        *_RUN_CHANGES,
        str(INFERENCE_PROMPT_RECORDED),
        str(CONTEXT_METADATA_CHANGED),
    )
    rows = connection.execute(
        "SELECT message_id, name, occurred_at, schema_version, data_json FROM message_log "
        "WHERE name IN (?, ?, ?, ?, ?, ?) AND seq <= ? ORDER BY seq",
        (*names, through),
    )
    runs: dict[RunId, StoredRun] = {}
    admitted: list[InferenceAdmission] = []
    seen = set(existing)
    goal_revision = 0
    for message_id, name, occurred_at, version, payload in rows:
        body = json.loads(decode_payload_bytes(payload))
        if name == str(CONTEXT_METADATA_CHANGED):
            if (
                ContextMetadataChanged.model_validate(body).previous_instructions
                is not None
            ):
                goal_revision += 1
        elif name == str(RUN_ADMITTED) or name in _RUN_CHANGES:
            migration = CONTEXT_MESSAGE_MIGRATIONS.get(parse_message_name(name))
            if migration is not None:
                body = migration.migrate_from(
                    body, from_version=SchemaVersion(version)
                ).payload
            run = StoredRunMessage.model_validate(body).run
            identity = run.invocation.run_id
            previous = runs.get(identity)
            if name == str(RUN_ADMITTED):
                run = run.model_copy(
                    update={
                        "admitted_message_id": MessageId(message_id),
                        "admitted_at": OccurredAt(occurred_at),
                    }
                )
            elif previous is not None:
                run = run.model_copy(
                    update={
                        "admitted_message_id": previous.admitted_message_id,
                        "admitted_at": previous.admitted_at,
                    }
                )
            runs[identity] = run
        else:
            if not isinstance(body, dict) or body.get("purpose") not in {
                "reply",
                "maintenance",
            }:
                continue
            inference_id = body.get("inference_id")
            run_id = body.get("run_id")
            model_id = body.get("model_id")
            if (
                not isinstance(inference_id, str)
                or not isinstance(run_id, str)
                or not isinstance(model_id, str)
            ):
                continue
            if inference_id in seen:
                continue
            run = runs.get(RunId(run_id))
            original = None if run is None else _original(run, runs)
            if run is None or original is None:
                continue
            record = historical_admission_record(
                run,
                original=original,
                configuration=run.configuration_ref,
                inference_id=OperationId(inference_id),
                model_id=model_id,
                evidence_message_id=MessageId(message_id),
                goal_revision=goal_revision,
            )
            if record is not None:
                admitted.append(record)
                seen.add(inference_id)
    # The Run admission in raw history precedes the provider dispatch. Its
    # stored current projection names the actual terminal Message, including
    # native replies whose reducer advanced the previously queued Run.
    present = {
        run.invocation.run_id: run
        for (payload,) in connection.execute(
            "SELECT payload_json FROM actor_state_record WHERE partition = ?",
            (CONTEXT_RUN.partition.value,),
        )
        for run in (StoredRun.model_validate_json(unpack_record_payload(payload)),)
    }
    projected: list[InferenceAdmission] = []
    for admission in admitted:
        if admission.origin.run_id is None:
            raise ValueError(
                "Retained Inference admission must name its actual old Run"
            )
        current = present.get(admission.origin.run_id)
        if (
            current is None
            or current.invocation.operation_id != admission.origin.operation_id
            or current.configuration_ref != admission.configuration_ref
        ):
            continue
        lifecycle = retained_lifecycle(current)
        if lifecycle is not None and lifecycle.terminal_message_id is not None:
            terminal = connection.execute(
                "SELECT occurred_at FROM message_log WHERE message_id = ? AND seq <= ?",
                (str(lifecycle.terminal_message_id), through),
            ).fetchone()
            if terminal is None or terminal[0] != lifecycle.settled_at:
                lifecycle = None
        projected.append(
            admission.model_copy(
                update={
                    "lifecycle": lifecycle,
                    "current_execution_skills": current.execution_skills
                    if current.execution_skills != admission.execution_skills
                    else None,
                    "interaction_mode": _interaction_mode(
                        connection, current.configuration_ref.sha256
                    ),
                }
            )
        )
    return tuple(projected)


def _materialize(connection: sqlite3.Connection, through: int) -> None:
    partition = CONTEXT_INFERENCE_ADMISSION.partition.value
    existing = {
        key
        for (key,) in connection.execute(
            "SELECT record_key FROM actor_state_record WHERE partition = ?",
            (partition,),
        )
    }
    admissions = _retained_admissions(
        connection, through, {parse_actor_state_record_key(key)[0] for key in existing}
    )
    if not admissions:
        return
    # The model is keyed by the existing Inference identity. Leave explicit
    # modern admissions intact when the older root revision already has them.
    records = []
    for ordinal, admission in enumerate(admissions, len(existing)):
        key = actor_state_record_key(str(admission.origin.operation_id))
        payload = canonical_model_json(admission)
        records.append(
            (
                partition,
                str(key),
                ordinal,
                pack_record_payload(payload),
                sha256(payload.encode("utf-8")).hexdigest(),
                through,
            )
        )
    if not records:
        return
    connection.execute(
        "INSERT INTO actor_state_partition (partition, record_count, last_changed_position) "
        "VALUES (?, ?, ?) ON CONFLICT(partition) DO UPDATE SET "
        "record_count=excluded.record_count, last_changed_position=excluded.last_changed_position",
        (partition, len(existing) + len(records), through),
    )
    connection.executemany(
        "INSERT INTO actor_state_record (partition, record_key, ordinal, payload_json, payload_sha256, last_changed_position) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        records,
    )
    descriptors = tuple(
        ActorStatePartitionDescriptor(
            partition=ActorStatePartition(name),
            record_count=count,
            last_changed_position=LogPosition(changed),
        )
        for name, count, changed in connection.execute(
            "SELECT partition, record_count, last_changed_position FROM actor_state_partition ORDER BY partition"
        )
    )
    connection.execute(
        "UPDATE actor_state_root SET root_sha256 = ? WHERE singleton = 1",
        (str(digest_partition_descriptors(descriptors)),),
    )


@register_generation_migrator(from_generation=5, to_generation=6)
def materialize_inference_admissions(connection: sqlite3.Connection) -> None:
    root = connection.execute(
        "SELECT scope, position FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is not None and root[0] == "context":
        _materialize(connection, root[1])
    connection.execute("PRAGMA user_version = 5")
