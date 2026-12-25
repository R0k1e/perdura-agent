"""Materialize outstanding native callback firings, in the upgrade of a released store."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator

from perdura.abi.json import JsonObject
from perdura.abi.plugin.events import SubscriptionId
from perdura.kernel.context.code_run_state import CodeGoalRevision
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
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    SchemaVersion,
)
from pydantic import TypeAdapter

from ..payload_bytes import decode_payload_bytes
from ..record_payload import pack_record_payload
from ..retired_partitions import RetiredPartition
from ..retired_waits_and_actions_upgrade import carried_command_firings
from .retired import captured_payload, retired_payloads
from .stored_records import record_key

_JSON_OBJECT = TypeAdapter(JsonObject)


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


def _goal_revision_on(connection: sqlite3.Connection, *, through: LogPosition) -> int:
    # Earlier experimental Hosts started from zero on a legacy store. Their
    # accepted native submissions and replies retain the version they saw.
    # Count later goal changes from that version, or from Context creation
    # when this store has never accepted native work.
    anchor = connection.execute(
        """
        WITH anchors(seq) AS (
            SELECT max(seq) FROM message_log
            WHERE name = 'code_run.submitted' AND seq <= ?
            UNION ALL
            SELECT max(seq) FROM message_log
            WHERE name = 'inference.reply_recorded' AND seq <= ?
        )
        SELECT seq, data_json FROM message_log
        WHERE seq = (SELECT max(seq) FROM anchors)
        """,
        (through, through),
    ).fetchone()
    position, revision = (0, 0)
    if anchor is not None:
        position = anchor[0]
        payload = json.loads(decode_payload_bytes(anchor[1]))
        if not isinstance(payload, dict):
            raise ValueError("Native submission or reply payload is invalid")
        revision = payload.get("goal_revision", 0)
        if type(revision) is not int or revision < 0:
            raise ValueError("Native goal revision is invalid")
    edits = connection.execute(
        "SELECT data_json FROM message_log WHERE name = ? AND seq > ? AND seq <= ?",
        (str(CONTEXT_METADATA_CHANGED), position, through),
    )
    return revision + sum(
        ContextMetadataChanged.model_validate_json(
            decode_payload_bytes(frame)
        ).previous_instructions
        is not None
        for (frame,) in edits
    )


def _outstanding(
    connection: sqlite3.Connection, *, owner: ContextId, through: LogPosition
) -> Iterator[PendingEventFiring]:
    subscriptions = {
        record.subscription.subscription_id: record
        for record in retired_payloads(
            connection, RetiredPartition.EVENT_SUBSCRIPTION, EventSubscriptionRecord
        )
    }
    if not subscriptions:
        return
    goal = tuple(
        retired_payloads(
            connection, RetiredPartition.CODE_GOAL_REVISION, CodeGoalRevision
        )
    )
    goal_revision = (
        goal[0].value if goal else _goal_revision_on(connection, through=through)
    )
    admitted = {
        str(key)
        for (key,) in connection.execute(
            "SELECT record_key FROM actor_state_record WHERE partition IN (?, ?, ?)",
            (
                RetiredPartition.CODE_RUN_PENDING,
                RetiredPartition.CODE_RUN_SETTLED,
                RetiredPartition.CODE_RUN_RECORD,
            ),
        )
    }
    carried = carried_command_firings(connection)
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
        if message_id in carried:
            # A command v0.1.4 selected and had not started: its fire fact
            # names no function, and v0.1.4 ran it whatever the instructions.
            carried_firing = PendingEventFiring(
                message_id=MessageId(message_id),
                position=LogPosition(position),
                subscription_id=fire.subscription_id,
                action=subscriptions[fire.subscription_id].subscription.action,
                source=fire.source,
                goal_revision=goal_revision,
            )
            if carried_firing.matches(subscriptions[fire.subscription_id], owner=owner):
                yield carried_firing
            continue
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
                record_key(str(identity)) in admitted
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
        partition = RetiredPartition.PENDING_EVENT_FIRING
        connection.execute(
            "INSERT INTO actor_state_partition "
            "(partition, record_count, last_changed_position) VALUES (?, ?, ?)",
            (partition, 0, position),
        )
        count = 0
        for firing in _outstanding(
            connection, owner=ContextId(owner), through=LogPosition(position)
        ):
            payload_json, payload_sha256 = captured_payload(firing)
            connection.execute(
                "INSERT INTO actor_state_record "
                "(partition, record_key, ordinal, payload_json, payload_sha256, "
                "last_changed_position) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    partition,
                    record_key(str(firing.message_id)),
                    count,
                    pack_record_payload(payload_json),
                    payload_sha256,
                    position,
                ),
            )
            count += 1
        connection.execute(
            "UPDATE actor_state_partition SET record_count = ? WHERE partition = ?",
            (count, partition),
        )


__all__ = ["materialize_pending_event_firings"]
