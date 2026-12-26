"""Build the one Inbox from conversation inputs, their frames and deliveries.

Revision 5 kept three records for an input: the conversation input naming
its source and claim, the frame holding the Message, and one delivery for
each Run recorded before native execution that it was given to. The upgrade
keeps one Inbox entry: the input with its frame, its claim and those Runs.

- A Run that read an input claims it, when nothing else did.
- A frame no conversation input names, given to a Run, is an input of the
  Context itself. It stays live only when it is a Channel Message someone else
  wrote and a Run that has not ended never read, to be answered; every other
  one is written settled, having ended with the Runs it was given to.
- Every frame and delivery that became an entry, or that nothing else names,
  is dropped with its partition.

`settle_inbox` settles the live entries whose consumer has ended once the
merged store reads as one state. A failed send's delivery
record keeps when its notice arrived and whether an execution read it.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from hashlib import sha256

from perdura.abi.execution.run_inbox_delivery import (
    InputClaim,
    InputClaimKind,
    RunInboxDeliveryPhase,
)
from perdura.abi.notice.message import EndpointMessageSource
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.inbox.frame import RunInboxFrame
from perdura.kernel.inbox.models import RunDelivery
from perdura.kernel.legacy.stored_execution import STORED_SETTLED_RUN_PHASES
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from ..record_payload import pack_record_payload, unpack_record_payload
from ..retired_partitions import RetiredPartition
from .retired import drop_retired, write_retired
from .stored_records import record_key

# Inputs consumed by awaiting code before the consumer was recorded.
_UNRECORDED_CODE_CONSUMER = "unrecorded"

_DELIVERIES = "context.delivery"
_DELIVERY_ABANDONED = "communication.delivery_abandoned"


class ReleasedInput(BaseModel):
    """An input on its way to its row, which also says whose work it goes on with.

    That is stated last: a notice of a send names its call only once the
    deliveries have become Operations.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    message_id: MessageId
    position: LogPosition
    source_context_id: ContextId
    source_message_id: MessageId
    channel_id: ChannelId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    claimed_by: InputClaim | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    frame: RunInboxFrame
    run_deliveries: tuple[RunDelivery, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )

    @property
    def name(self) -> MessageName:
        return self.frame.meta.name


class ContextConversationInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    message_id: MessageId
    source_context_id: ContextId
    source_message_id: MessageId
    channel_id: ChannelId | None = None
    position: LogPosition
    assigned_run_id: RunId | None = None
    claimed_by: InputClaim | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="before")
    @classmethod
    def _decode_consumed_flag(cls, value: object) -> object:
        # Stores written before claims were recorded hold a bare flag.
        if isinstance(value, dict) and "code_reply_consumed" in value:
            decoded = dict(value)
            if decoded.pop("code_reply_consumed") and decoded.get("claimed_by") is None:
                decoded["claimed_by"] = {
                    "kind": InputClaimKind.CODE.value,
                    "consumer_id": _UNRECORDED_CODE_CONSUMER,
                }
            return decoded
        return value

    @property
    def claimed(self) -> bool:
        return self.claimed_by is not None

    @property
    def unowned(self) -> bool:
        """Whether no Run holds this input and no consumer took it."""

        return self.assigned_run_id is None and self.claimed_by is None


def build_inbox(connection: sqlite3.Connection) -> None:
    root = connection.execute(
        "SELECT scope, owner_id FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is None or root[0] != "context":
        return
    own = ContextId(str(root[1]))
    frames = {
        frame.message_id: (frame, changed)
        for frame, changed in (
            (RunInboxFrame.model_validate_json(unpack_record_payload(payload)), changed)
            for payload, changed in _records(
                connection, RetiredPartition.RUN_INBOX_FRAME
            )
        )
    }
    deliveries: dict[MessageId, list[tuple[RunDelivery, LogPosition]]] = defaultdict(
        list
    )
    for payload, _ in _records(connection, RetiredPartition.RUN_INBOX_DELIVERY):
        stored = json.loads(unpack_record_payload(payload))
        deliveries[MessageId(stored["message_id"])].append(
            (
                RunDelivery(
                    run_id=RunId(stored["run_id"]),
                    phase=RunInboxDeliveryPhase(
                        stored.get("phase", RunInboxDeliveryPhase.PENDING.value)
                    ),
                ),
                LogPosition(stored["position"]),
            )
        )
    settled_runs = _settled_runs(connection)
    inputs = [
        (
            ContextConversationInput.model_validate_json(
                unpack_record_payload(payload)
            ),
            changed,
        )
        for payload, changed in _records(
            connection, RetiredPartition.CONVERSATION_INPUT
        )
    ]
    entries: list[tuple[ReleasedInput, int]] = []
    # A fact given only to Runs stays an input only while a Run that has not
    # ended still waits to read a Message of a Channel; every other one ended
    # with the Runs it was given to.
    ended: list[tuple[ReleasedInput, int]] = []
    named: set[MessageId] = set()
    for item, changed in inputs:
        named.add(item.message_id)
        found = frames.get(item.message_id)
        if found is None:
            raise ValueError(
                f"A conversation input has no frame; message_id={item.message_id!r}"
            )
        frame, frame_changed = found
        given = tuple(delivery for delivery, _ in deliveries.get(item.message_id, ()))
        entries.append(
            (
                ReleasedInput(
                    message_id=item.message_id,
                    position=item.position,
                    source_context_id=item.source_context_id,
                    source_message_id=item.source_message_id,
                    channel_id=item.channel_id,
                    claimed_by=item.claimed_by or _read_by(given),
                    frame=frame,
                    run_deliveries=given,
                ),
                max(changed, frame_changed),
            )
        )
    for message_id, (frame, changed) in frames.items():
        given_at = deliveries.get(message_id)
        if message_id in named or not given_at:
            continue
        given = tuple(delivery for delivery, _ in given_at)
        waiting = (
            frame.meta.name == MESSAGE_POSTED
            and not _wrote(own, frame)
            and any(
                not delivery.read and delivery.run_id not in settled_runs
                for delivery in given
            )
        )
        (entries if waiting else ended).append(
            (
                ReleasedInput(
                    message_id=message_id,
                    position=min(position for _, position in given_at),
                    source_context_id=own,
                    source_message_id=message_id,
                    channel_id=_channel(frame),
                    claimed_by=_read_by(given),
                    frame=frame,
                    run_deliveries=given,
                ),
                changed,
            )
        )
    entries.sort(key=lambda item: int(item[0].position))
    ended.sort(key=lambda item: int(item[0].position))
    _mark_failed_sends(
        connection,
        {
            entry.message_id: _failure_read(entry, settled_runs)
            for entry, _ in (*entries, *ended)
            if entry.name == _DELIVERY_ABANDONED
        },
        {
            message_id: frame.payload
            for message_id, (frame, _) in frames.items()
            if frame.meta.name == _DELIVERY_ABANDONED
        },
    )
    write_retired(
        connection,
        RetiredPartition.INBOX_ENTRY,
        [
            (record_key(str(entry.message_id)), entry, changed)
            for entry, changed in entries
        ],
    )
    write_retired(
        connection,
        RetiredPartition.INBOX_SETTLED,
        [
            (
                str(
                    record_key(
                        str(entry.message_id),
                        str(entry.source_context_id),
                        str(entry.source_message_id),
                        str(entry.name),
                    )
                ),
                entry,
                changed,
            )
            for entry, changed in ended
        ],
    )
    for retired in (
        RetiredPartition.CONVERSATION_INPUT,
        RetiredPartition.RUN_INBOX_FRAME,
        RetiredPartition.RUN_INBOX_DELIVERY,
    ):
        drop_retired(connection, retired.value)


def _records(
    connection: sqlite3.Connection, partition: RetiredPartition
) -> list[tuple[object, int]]:
    return [
        (payload, int(changed))
        for payload, changed in connection.execute(
            "SELECT payload_json, last_changed_position FROM actor_state_record "
            "WHERE partition = ? ORDER BY ordinal",
            (partition.value,),
        )
    ]


def _settled_runs(connection: sqlite3.Connection) -> frozenset[RunId]:
    # A large Run record is stored compressed, so each is read whole.
    settled: set[RunId] = set()
    for (payload,) in connection.execute(
        "SELECT payload_json FROM actor_state_record WHERE partition = ?",
        (RetiredPartition.RUN.value,),
    ):
        run = json.loads(unpack_record_payload(payload))
        if run.get("phase") in STORED_SETTLED_RUN_PHASES:
            settled.add(RunId(run["invocation"]["run_id"]))
    return frozenset(settled)


def _read_by(given: tuple[RunDelivery, ...]) -> InputClaim | None:
    """The claim of the first Run that read the input, if one did."""

    reader = next((delivery for delivery in given if delivery.read), None)
    return (
        None
        if reader is None
        else InputClaim(kind=InputClaimKind.RUN, consumer_id=str(reader.run_id))
    )


def _wrote(own: ContextId, frame: RunInboxFrame) -> bool:
    """Whether the Agent itself posted it: the releases gave its Runs that too."""

    source = frame.meta.source
    return isinstance(
        source, EndpointMessageSource
    ) and source.endpoint_id == context_endpoint_id(own)


def _channel(frame: RunInboxFrame) -> ChannelId | None:
    payload = frame.payload
    if frame.meta.name != MESSAGE_POSTED or not isinstance(payload, dict):
        return None
    channel = payload.get("channel_id")
    return ChannelId(channel) if isinstance(channel, str) else None


def _failure_read(entry: ReleasedInput, settled_runs: frozenset[RunId]) -> bool:
    """Whether an execution read, or holds to read, a failed send's notice.

    A Run read it once its delivery was consumed, and holds it while it has
    not settled; a native execution read it once it claimed the input.
    """

    if entry.run_deliveries:
        return any(
            delivery.read or delivery.run_id not in settled_runs
            for delivery in entry.run_deliveries
        )
    return entry.claimed_by is not None


def _mark_failed_sends(
    connection: sqlite3.Connection,
    read: dict[MessageId, bool],
    notices: dict[MessageId, JsonValue],
) -> None:
    if not notices:
        return
    updates = []
    for message_id, payload in notices.items():
        delivery_id = payload.get("delivery_id") if isinstance(payload, dict) else None
        if not isinstance(delivery_id, str):
            continue
        key = record_key(delivery_id)
        row = connection.execute(
            "SELECT payload_json FROM actor_state_record "
            "WHERE partition = ? AND record_key = ?",
            (_DELIVERIES, key),
        ).fetchone()
        if row is None:
            continue
        # A notice that is no input any more was read by no one.
        text = json.dumps(
            json.loads(unpack_record_payload(row[0]))
            | {"failure_read": read.get(message_id, False)}
        )
        digest = sha256(text.encode("utf-8")).hexdigest()
        updates.append((pack_record_payload(text), digest, _DELIVERIES, key))
    connection.executemany(
        "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ? "
        "WHERE partition = ? AND record_key = ?",
        updates,
    )


__all__ = ["ReleasedInput", "build_inbox"]
