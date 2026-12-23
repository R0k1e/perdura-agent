"""Materialize outstanding native callback firings, in the revision 6 step."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator

from perdura.abi.json import JsonObject
from perdura.abi.plugin.events import SubscriptionId
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SUBSCRIPTION_UPDATED,
)
from perdura.kernel.context.events.models import (
    EventFired,
    EventSubscriptionRecord,
    EventSubscriptionUpdated,
)
from perdura.kernel.context.events.pending_firings import PendingEventFiring
from perdura.kernel.context.message_migrations import CONTEXT_MESSAGE_MIGRATIONS
from perdura.kernel.context.metadata_commands import (
    CONTEXT_METADATA_CHANGED,
    ContextMetadataChanged,
)
from perdura.kernel.context.partitions.code_run import (
    CONTEXT_CODE_RUN_PENDING,
    CONTEXT_CODE_RUN_RECORD,
    CONTEXT_CODE_RUN_SETTLED,
)
from perdura.kernel.context.partitions.metadata import CONTEXT_CODE_GOAL_REVISION
from perdura.kernel.context.partitions.subscription import (
    CONTEXT_EVENT_SUBSCRIPTION,
    CONTEXT_PENDING_EVENT_FIRING,
)
from perdura.kernel.messaging.actor_current_state import (
    ActorStateDigest,
    ActorStatePayload,
    ActorStateRecordKey,
    ActorStateRecordValue,
    ActorStateStoredRecord,
    actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_contracts import ActorStatePartitionContract
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    SchemaVersion,
)
from pydantic import BaseModel, TypeAdapter

from ..current_state_record import context_goal_revision_on
from ..partition_rewrite import reseal_partition_root
from ..payload_bytes import decode_payload_bytes
from ..record_payload import pack_record_payload, unpack_record_payload

_JSON_OBJECT = TypeAdapter(JsonObject)


def _records[PayloadT: BaseModel](
    connection: sqlite3.Connection,
    contract: ActorStatePartitionContract[PayloadT],
) -> Iterator[PayloadT]:
    for key, ordinal, payload, digest, position in connection.execute(
        "SELECT record_key, ordinal, payload_json, payload_sha256, "
        "last_changed_position FROM actor_state_record "
        "WHERE partition = ? ORDER BY ordinal",
        (contract.partition.value,),
    ):
        yield contract.decode_record(
            ActorStateStoredRecord(
                partition=contract.partition,
                record_key=ActorStateRecordKey(key),
                ordinal=ordinal,
                payload_json=ActorStatePayload(unpack_record_payload(payload)),
                payload_sha256=ActorStateDigest(digest),
                last_changed_position=LogPosition(position),
            )
        )


def _action_boundaries(
    connection: sqlite3.Connection,
    subscriptions: dict[SubscriptionId, EventSubscriptionRecord],
    *,
    through: LogPosition,
) -> dict[SubscriptionId, LogPosition]:
    """An action changed away and back cannot revive its earlier occurrences."""
    boundaries: dict[SubscriptionId, LogPosition] = {}
    migration = CONTEXT_MESSAGE_MIGRATIONS[EVENT_SUBSCRIPTION_UPDATED]
    for position, version, payload in connection.execute(
        "SELECT seq, schema_version, data_json FROM message_log "
        "WHERE name = ? AND seq <= ? ORDER BY seq DESC",
        (str(EVENT_SUBSCRIPTION_UPDATED), through),
    ):
        previous = EventSubscriptionUpdated.model_validate(
            migration.migrate_from(
                _JSON_OBJECT.validate_json(decode_payload_bytes(payload)),
                from_version=SchemaVersion(version),
            ).payload
        ).subscription
        subscription_id = previous.subscription_id
        current = subscriptions.get(subscription_id)
        if current is None or subscription_id in boundaries:
            continue
        if (
            previous.action != current.subscription.action
            or previous.owner_context_id != current.subscription.owner_context_id
            or previous.origin != current.subscription.origin
        ):
            boundaries[subscription_id] = LogPosition(position)
    return boundaries


def _latest_goal_change(
    connection: sqlite3.Connection, *, through: LogPosition
) -> LogPosition:
    for position, payload in connection.execute(
        "SELECT seq, data_json FROM message_log "
        "WHERE name = ? AND seq <= ? ORDER BY seq DESC",
        (str(CONTEXT_METADATA_CHANGED), through),
    ):
        if (
            ContextMetadataChanged.model_validate_json(
                decode_payload_bytes(payload)
            ).previous_instructions
            is not None
        ):
            return LogPosition(position)
    return LogPosition(0)


def _outstanding(
    connection: sqlite3.Connection, *, owner: ContextId, through: LogPosition
) -> Iterator[PendingEventFiring]:
    subscriptions = {
        record.subscription.subscription_id: record
        for record in _records(connection, CONTEXT_EVENT_SUBSCRIPTION)
    }
    if not subscriptions:
        return
    goal = tuple(_records(connection, CONTEXT_CODE_GOAL_REVISION))
    goal_revision = (
        goal[0].value if goal else context_goal_revision_on(connection, through=through)
    )
    admitted = {
        ActorStateRecordKey(key)
        for (key,) in connection.execute(
            "SELECT record_key FROM actor_state_record WHERE partition IN (?, ?, ?)",
            (
                CONTEXT_CODE_RUN_PENDING.partition.value,
                CONTEXT_CODE_RUN_SETTLED.partition.value,
                CONTEXT_CODE_RUN_RECORD.partition.value,
            ),
        )
    }
    boundaries = _action_boundaries(connection, subscriptions, through=through)
    goal_change = _latest_goal_change(connection, through=through)
    migration = CONTEXT_MESSAGE_MIGRATIONS[EVENT_FIRED]
    for position, message_id, version, payload in connection.execute(
        "SELECT seq, message_id, schema_version, data_json FROM message_log "
        "WHERE name = ? AND seq <= ? ORDER BY seq",
        (str(EVENT_FIRED), through),
    ):
        current = migration.migrate_from(
            _JSON_OBJECT.validate_json(decode_payload_bytes(payload)),
            from_version=SchemaVersion(version),
        ).payload
        fire = EventFired.model_validate(current)
        if LogPosition(position) < max(
            goal_change, boundaries.get(fire.subscription_id, LogPosition(0))
        ):
            continue
        pending = PendingEventFiring.from_fire(
            fire,
            message_id=MessageId(message_id),
            position=LogPosition(position),
            record=subscriptions.get(fire.subscription_id),
            owner=owner,
            goal_revision=goal_revision,
        )
        # Releases before this format skipped a handler registered under other
        # instructions, so the upgrade must not run its past occurrences now.
        record = subscriptions.get(fire.subscription_id)
        skipped = record is not None and record.code_goal_revision not in {
            None,
            goal_revision,
        }
        if (
            pending is None
            or skipped
            or any(
                actor_state_record_key(str(identity)) in admitted
                for identity in pending.code_run_ids
            )
        ):
            continue
        yield pending


def materialize_pending_event_firings(connection: sqlite3.Connection) -> None:
    """Scan retained fire facts once, on the unpublished upgrade copy."""
    root = connection.execute(
        "SELECT scope, owner_id, position FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is not None and root[0] == "context":
        _, owner, position = root
        partition = CONTEXT_PENDING_EVENT_FIRING.partition
        connection.execute(
            "INSERT INTO actor_state_partition "
            "(partition, record_count, last_changed_position) VALUES (?, ?, ?)",
            (partition.value, 0, position),
        )
        count = 0
        for firing in _outstanding(
            connection, owner=ContextId(owner), through=LogPosition(position)
        ):
            record = ActorStateRecordValue.capture(
                partition=partition,
                record_key=actor_state_record_key(str(firing.message_id)),
                ordinal=count,
                payload=firing,
            )
            connection.execute(
                "INSERT INTO actor_state_record "
                "(partition, record_key, ordinal, payload_json, payload_sha256, "
                "last_changed_position) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    partition.value,
                    str(record.record_key),
                    record.ordinal,
                    pack_record_payload(str(record.payload_json)),
                    str(record.payload_sha256),
                    position,
                ),
            )
            count += 1
        connection.execute(
            "UPDATE actor_state_partition SET record_count = ? WHERE partition = ?",
            (count, partition.value),
        )
        reseal_partition_root(connection)


__all__ = ["materialize_pending_event_firings"]
