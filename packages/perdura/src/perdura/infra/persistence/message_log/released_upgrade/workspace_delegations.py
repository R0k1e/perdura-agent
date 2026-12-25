"""Make each released hand-off still open a native delegation of its creator.

A released build linked an Agent and the workspace or child it opened only by
the child's goal: the goal named its creator, and the creator heard when the
goal settled. This build tells a delegator how delegated work ends. So a child
whose goal had no outcome becomes the receiver of a delegation its creator
made, with the ids the creator's own delegate call derives from the released
Operation that opened it, and the records and facts each store keeps of one:

- the child holds the WorkItem the delegation asks for, already active, and
  the request posted by the creator on their channel. The released Run that
  worked for the goal has taken that request, so it wakes nothing. Neither
  does it wake a helper that has not begun: its opening asks for the goal;
- the creator holds the delegation in its ledger and the fact it sent it.

A child that a person opened, or whose goal had settled, is left as it was,
and so is one whose creator was told its result and asked it nothing since:
it owes nothing more. A goal longer than a task may be is cut, saying where
it is whole: the request holds all of it.

Each store decides from the child's goal and the rows both logs keep: the
child's store from its own, the creator's from the child's store as the
release left it, or, once that store is upgraded, from the WorkItem fact its
upgrade appended. The creator finds its children in the Instance directory,
which is published first.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from functools import cached_property, partial
from pathlib import Path

from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import new_post
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.context.change import (
    WorkChangeCause,
    WorkChangeLine,
    WorkChangeTransition,
    context_changed_messages,
)
from perdura.kernel.context.delegation import (
    DELEGATION_TASK_MAX_CHARS,
    RECEIVE_DELEGATION,
    RECORD_DELEGATION,
    WORK_DELEGATED,
    DelegationSent,
    ReceiveDelegation,
    RecordDelegation,
    delegation_channel,
)
from perdura.kernel.context.delegation_records import DelegationRecord
from perdura.kernel.context.message_migrations import context_message_version
from perdura.kernel.context.work.messages import WORK_CREATED, WORK_STARTED
from perdura.kernel.context.work.models import WorkCreated, WorkStarted
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import (
    WorkDelegation,
    WorkItemDefinition,
    WorkItemRecord,
    WorkRef,
)
from perdura.kernel.context.work.runtime_message import message
from perdura.kernel.inbox.frame import inbox_frame
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.messaging.rows import RowPage
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    WorkItemId,
)
from perdura.primitive.object_identity import ObjectKind, short_id_from_digest
from pydantic import BaseModel, ConfigDict, JsonValue

from ...context.layout import context_store_path
from ...instance.store_layout import instance_private_root, store_message_log_path
from ..object_rows import SQLiteRows
from ..payload_bytes import decode_payload_bytes
from ..record_payload import pack_record_payload
from ..retired_partitions import RetiredPartition
from .namespace_owner import store_directory
from .other_store import read_other_store
from .retired import captured_payload, write_retired
from .retired_work import append_settlements
from .stored_records import record_key, released_owner, released_records

_METADATA = "context.metadata"
_ADMISSIONS = "context.inference_admission"
_DIRECTORY = "instance.context_directory_entry"
_DIRECTORY_ROWS = "context_entry"
_RELEASED_REVISION = 1
_RESULT_DELIVERED = "context.result_delivered"
# The source a native delegation's own facts carry.
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("context-delegation"),
)


class _Shape(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class _Creator(_Shape):
    context_id: str
    operation_id: str
    execution_id: str | None = None


class _Signature(_Shape):
    creator: _Creator | None = None


class _Metadata(_Shape):
    context_id: str
    parent_context_id: str | None = None
    opened_message_id: str | None = None
    layer: AgentRole | None = None
    goal: str | None = None
    goal_outcome: JsonValue = None
    goal_signature: _Signature | None = None


class _Intent(_Shape):
    context_id: str
    parent_context_id: str | None = None
    goal: str | None = None
    goal_signature: _Signature | None = None


class _DirectoryEntry(_Shape):
    intent: _Intent


class _Origin(_Shape):
    operation_id: str
    run_id: str | None = None
    input_message_id: str


class _Admission(_Shape):
    origin: _Origin


class _Posted(_Shape):
    channel_id: str
    sender_endpoint_id: str


@dataclass(frozen=True)
class _HandOff:
    """One child goal still open, with the ids its creator's delegate derives."""

    delegator: ContextId
    receiver: ContextId
    # The released Operation that opened the child, and the Run that made it.
    operation_id: str
    execution_id: str | None
    # The goal as the release kept it; the task names it within the bound.
    goal: str

    @cached_property
    def _digest(self) -> str:
        return derive_intent_digest("work.delegate", self.delegator, self.operation_id)

    @property
    def command_id(self) -> CommandId:
        return CommandId(self._digest)

    @property
    def delegation_id(self) -> MessageId:
        return derive_message_id(self.command_id, 0)

    @property
    def request_message_id(self) -> MessageId:
        return derive_message_id(self.command_id, 1)

    @property
    def work_item_id(self) -> WorkItemId:
        return WorkItemId(short_id_from_digest(ObjectKind.WORK_ITEM, self._digest))

    @property
    def receive_command_id(self) -> CommandId:
        return CommandId(
            derive_intent_digest("work.receive_delegation", str(self.delegation_id))
        )

    @property
    def created_message_id(self) -> MessageId:
        return derive_message_id(self.receive_command_id, 0)

    @property
    def started_message_id(self) -> MessageId:
        return derive_message_id(self.receive_command_id, 1)

    @property
    def task(self) -> str:
        """The goal, cut to the bound a task has, saying where it is whole."""

        if len(self.goal) <= DELEGATION_TASK_MAX_CHARS:
            return self.goal
        note = f"\n[Cut here: the whole task is message {self.request_message_id}.]"
        return self.goal[: DELEGATION_TASK_MAX_CHARS - len(note)] + note


def _open_hand_off(metadata: _Metadata) -> _HandOff | None:
    """The hand-off of a child whose creator is its parent and still waits."""

    signature = metadata.goal_signature
    creator = None if signature is None else signature.creator
    if (
        creator is None
        or metadata.goal_outcome is not None
        or not metadata.goal
        or creator.context_id != metadata.parent_context_id
    ):
        return None
    return _HandOff(
        delegator=ContextId(creator.context_id),
        receiver=ContextId(metadata.context_id),
        operation_id=creator.operation_id,
        execution_id=creator.execution_id,
        goal=metadata.goal,
    )


def delegate_open_hand_offs(connection: sqlite3.Connection) -> None:
    """Write this store's side of each open hand-off it takes part in."""

    owner = released_owner(connection)
    if owner is None or owner.scope != "context":
        return
    (stored,) = released_records(connection, _METADATA)
    metadata = _Metadata.model_validate_json(stored.body)
    own = ContextId(metadata.context_id)
    root = _instance_root(connection, own)
    received = _open_hand_off(metadata)
    if received is not None and _owed(
        received,
        connection,
        None if root is None else context_store_path(root, received.delegator),
    ):
        _receive(connection, received, metadata)
    sent = () if root is None else tuple(_hand_offs_of(connection, root, own))
    if sent:
        _record(connection, sent)


def _latest_time(connection: sqlite3.Connection) -> OccurredAt:
    (at,) = connection.execute("SELECT max(occurred_at) FROM message_log").fetchone()
    return OccurredAt(float(at))


def _receive(
    connection: sqlite3.Connection, hand_off: _HandOff, metadata: _Metadata
) -> None:
    """The child takes the request and the active WorkItem in one batch."""

    at = _latest_time(connection)
    channel_id, sender = delegation_channel(hand_off.receiver, hand_off.delegator)
    delegation = WorkDelegation(
        delegation_id=hand_off.delegation_id,
        delegator_context_id=hand_off.delegator,
        request_message_id=hand_off.request_message_id,
    )
    definition = WorkItemDefinition(
        work_item_id=hand_off.work_item_id,
        context_id=hand_off.receiver,
        goal=hand_off.task,
        origin=WorkItemOrigin.RUNTIME,
        delegation=delegation,
    )
    facts = (
        message(
            WORK_CREATED,
            hand_off.created_message_id,
            at,
            WorkCreated(
                work_item=definition, initial_refs=(hand_off.request_message_id,)
            ),
        ),
        message(
            WORK_STARTED,
            hand_off.started_message_id,
            at,
            WorkStarted(work_item_id=hand_off.work_item_id),
        ),
    )
    lines = tuple(
        WorkChangeLine(
            transition=transition,
            goal=hand_off.task,
            owner_context_id=hand_off.receiver,
            cause=WorkChangeCause.RUNTIME,
        )
        for transition in (WorkChangeTransition.CREATED, WorkChangeTransition.STARTED)
    )
    request = new_post(
        hand_off.request_message_id,
        channel_id=channel_id,
        sender=sender,
        says=hand_off.goal,
        at=at,
    ).message
    posted = Message(
        meta=MessageMeta(
            id=hand_off.request_message_id,
            name=MESSAGE_POSTED,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT, endpoint_id=sender
            ),
            at=at,
            caused_by=hand_off.created_message_id,
        ),
        data=MessagePosted(channel_id=channel_id),
    )
    batch = (*facts, *context_changed_messages(facts, lines), posted)
    command = Command(
        command_id=hand_off.receive_command_id,
        name=RECEIVE_DELEGATION,
        data=ReceiveDelegation(
            receiver_context_id=hand_off.receiver,
            delegation_id=hand_off.delegation_id,
            delegator_context_id=hand_off.delegator,
            work_item_id=hand_off.work_item_id,
            request_message_id=hand_off.request_message_id,
            task=hand_off.task,
            created_message_id=hand_off.created_message_id,
            started_message_id=hand_off.started_message_id,
            occurred_at=at,
        ),
    )
    end = append_settlements(connection, ((command, batch),))
    started = LogPosition(end - len(batch) + 2)
    item = WorkItemRecord(
        work_item_id=hand_off.work_item_id,
        context_id=hand_off.receiver,
        goal=hand_off.task,
        origin=WorkItemOrigin.RUNTIME,
        delegation=delegation,
        refs=(WorkRef(message_id=hand_off.request_message_id, channel_id=channel_id),),
    )
    item = item.model_copy(
        update={
            "clock": item.clock.model_copy(
                update={
                    "created_at": at,
                    "updated_at": at,
                    "position": started,
                    "events": (at, at),
                }
            )
        }
    )
    _append(
        connection,
        RetiredPartition.WORK_ITEM,
        str(item.work_item_id),
        item,
        started,
    )
    _append(
        connection,
        RetiredPartition.COMMUNICATION_MESSAGE,
        hand_off.request_message_id,
        request,
        LogPosition(end),
    )
    if _opening_asks(connection, metadata):
        return
    consumer = _goal_inference(connection, metadata)
    _append(
        connection,
        RetiredPartition.INBOX_ENTRY,
        hand_off.request_message_id,
        InboxEntry(
            message_id=hand_off.request_message_id,
            position=LogPosition(end),
            source_context_id=hand_off.receiver,
            source_message_id=hand_off.request_message_id,
            channel_id=channel_id,
            claimed_by=None
            if consumer is None
            else InputClaim(kind=InputClaimKind.INFERENCE, consumer_id=consumer),
            frame=inbox_frame(posted, context_message_version(MESSAGE_POSTED)),
        ),
        LogPosition(end),
    )


def _opening_asks(connection: sqlite3.Connection, metadata: _Metadata) -> bool:
    """Whether the first Inference answers the opening, which is the same goal.

    A workspace that has not begun answers the request instead.
    """

    return metadata.layer is not AgentRole.WORKSPACE and not _records(
        connection, _ADMISSIONS
    )


def _goal_inference(connection: sqlite3.Connection, metadata: _Metadata) -> str | None:
    """The Inference the released Run that worked for the goal became."""

    for record in _records(connection, _ADMISSIONS):
        admission = _Admission.model_validate_json(record.body)
        if (
            admission.origin.run_id is not None
            and admission.origin.input_message_id == metadata.opened_message_id
        ):
            return admission.origin.operation_id
    return None


def _record(connection: sqlite3.Connection, hand_offs: tuple[_HandOff, ...]) -> None:
    """The creator records each delegation it sent, in directory order."""

    at = _latest_time(connection)
    sent = [
        DelegationSent(
            delegation_id=hand_off.delegation_id,
            delegator_context_id=hand_off.delegator,
            receiver_context_id=hand_off.receiver,
            work_item_id=hand_off.work_item_id,
            request_message_id=hand_off.request_message_id,
            task=hand_off.task,
            anchor_message_id=_anchor(connection, hand_off),
        )
        for hand_off in hand_offs
    ]
    end = append_settlements(
        connection,
        [
            (
                Command(
                    command_id=hand_off.command_id,
                    name=RECORD_DELEGATION,
                    data=RecordDelegation(sent=item, occurred_at=at, source=_SOURCE),
                ),
                (
                    Message(
                        meta=MessageMeta(
                            id=item.delegation_id,
                            name=WORK_DELEGATED,
                            source=_SOURCE,
                            at=at,
                        ),
                        data=item,
                    ),
                ),
            )
            for hand_off, item in zip(hand_offs, sent, strict=True)
        ],
    )
    write_retired(
        connection,
        RetiredPartition.DELEGATION,
        [
            (
                record_key(str(item.delegation_id)),
                DelegationRecord(
                    delegation_id=item.delegation_id,
                    receiver_context_id=item.receiver_context_id,
                    work_item_id=item.work_item_id,
                    request_message_id=item.request_message_id,
                    task=item.task,
                    anchor_message_id=item.anchor_message_id,
                    sent_at=at,
                ),
                end - len(sent) + 1 + index,
            )
            for index, item in enumerate(sent)
        ],
    )


def _anchor(connection: sqlite3.Connection, hand_off: _HandOff) -> MessageId | None:
    """The person's message the Run that opened the child answered, if any.

    A native delegation of Personal hangs under that message.
    """

    own = hand_off.delegator
    for record in _records(connection, _ADMISSIONS):
        origin = _Admission.model_validate_json(record.body).origin
        if origin.run_id is None or origin.run_id != hand_off.execution_id:
            continue
        key = record_key(origin.input_message_id)
        for stored in _records(connection, RetiredPartition.COMMUNICATION_MESSAGE):
            if stored.key != key:
                continue
            posted = _Posted.model_validate_json(stored.body)
            if posted.channel_id == operator_channel_id(
                own
            ) and posted.sender_endpoint_id == dashboard_endpoint_id(own):
                return MessageId(origin.input_message_id)
    return None


def _instance_root(connection: sqlite3.Connection, own: ContextId) -> Path | None:
    """The Instance root this Context store lies in, with its Instance store."""

    directory = store_directory(connection)
    if directory is None:
        return None
    root = directory.parent.parent
    instance = store_message_log_path(instance_private_root(root))
    if context_store_path(root, own).parent != directory or not instance.is_file():
        return None
    return root


def _hand_offs_of(
    connection: sqlite3.Connection, root: Path, own: ContextId
) -> Iterator[_HandOff]:
    """The open hand-offs this Context made, as each child's store states them."""

    instance = store_message_log_path(instance_private_root(root))
    for intent in _directory(instance):
        signature = intent.goal_signature
        creator = None if signature is None else signature.creator
        if creator is None or creator.context_id != own:
            continue
        store = context_store_path(root, ContextId(intent.context_id))
        if not store.is_file():
            continue
        told = _results_told(connection, ContextId(intent.context_id))
        found = read_other_store(
            store,
            partial(_child_hand_off, told, own, intent.context_id, creator),
            damaged=partial(_unread_hand_off, told, own, intent, creator),
            without="what it says of the work its creator gave it",
        )
        if found is not None:
            yield found


def _unread_hand_off(
    told: Sequence[float], own: ContextId, intent: _Intent, creator: _Creator
) -> _HandOff | None:
    """The hand-off to a child whose store is damaged, as this side knows it.

    It is open unless this Context was told a result, so the child finds it
    recorded once its store is restored. Work asked for again after a told
    result is not recorded: only the child's store says that it was.
    """

    if told or not intent.goal or intent.parent_context_id != own:
        return None
    return _HandOff(
        delegator=own,
        receiver=ContextId(intent.context_id),
        operation_id=creator.operation_id,
        execution_id=creator.execution_id,
        goal=intent.goal,
    )


def _child_hand_off(
    told: Sequence[float],
    own: ContextId,
    child: str,
    creator: _Creator,
    ro: sqlite3.Connection,
) -> _HandOff | None:
    (revision,) = ro.execute("PRAGMA user_version").fetchone()
    if revision == _RELEASED_REVISION:
        (stored,) = released_records(ro, _METADATA)
        found = _open_hand_off(_Metadata.model_validate_json(stored.body))
        if found is None or found.delegator != own:
            return None
        return found if _owed_in(found, ro, told) else None
    # Upgraded already: its upgrade appended the WorkItem fact if it was open.
    hand_off = _HandOff(
        delegator=own,
        receiver=ContextId(child),
        operation_id=creator.operation_id,
        execution_id=creator.execution_id,
        goal="-",
    )
    row = ro.execute(
        "SELECT data_json FROM message_log WHERE message_id = ? AND name = ?",
        (hand_off.created_message_id, WORK_CREATED),
    ).fetchone()
    if row is None:
        return None
    created = json.loads(decode_payload_bytes(row[0]))
    return _HandOff(
        delegator=own,
        receiver=ContextId(child),
        operation_id=creator.operation_id,
        execution_id=creator.execution_id,
        goal=str(created["work_item"]["goal"]),
    )


def _directory(instance: Path) -> tuple[_Intent, ...]:
    """The creation intents of the Instance directory, in its order."""

    with closing(
        sqlite3.connect(f"{instance.resolve().as_uri()}?mode=ro", uri=True)
    ) as ro:
        (revision,) = ro.execute("PRAGMA user_version").fetchone()
        bodies = (
            [record.body for record in released_records(ro, _DIRECTORY)]
            if revision == _RELEASED_REVISION
            else [
                row.body
                for row in SQLiteRows(ro, LogPosition(0)).select(
                    _DIRECTORY_ROWS, RowPage()
                )
            ]
        )
    return tuple(_DirectoryEntry.model_validate_json(body).intent for body in bodies)


def _records(connection: sqlite3.Connection, partition: str):
    exists = connection.execute(
        "SELECT 1 FROM actor_state_partition WHERE partition = ?", (partition,)
    ).fetchone()
    return () if exists is None else tuple(released_records(connection, partition))


def _append(
    connection: sqlite3.Connection,
    partition: str,
    key: str,
    payload: BaseModel,
    changed: LogPosition,
) -> None:
    """Add one record after a partition's others, creating the partition."""

    text, digest = captured_payload(payload)
    connection.execute(
        "INSERT INTO actor_state_partition (partition, record_count, "
        "last_changed_position) VALUES (?, 0, ?) ON CONFLICT(partition) DO NOTHING",
        (partition, changed),
    )
    connection.execute(
        "INSERT INTO actor_state_record (partition, record_key, ordinal, "
        "payload_json, payload_sha256, last_changed_position) VALUES "
        "(?, ?, (SELECT count(*) FROM actor_state_record WHERE partition = ?), "
        "?, ?, ?)",
        (
            partition,
            record_key(key),
            partition,
            pack_record_payload(text),
            digest,
            changed,
        ),
    )
    connection.execute(
        "UPDATE actor_state_partition SET record_count = record_count + 1, "
        "last_changed_position = max(last_changed_position, ?) WHERE partition = ?",
        (changed, partition),
    )


def _owed(
    hand_off: _HandOff, workspace: sqlite3.Connection, creator: Path | None
) -> bool:
    """Whether the child still owes its creator, read from the creator's log."""

    if creator is None or not creator.is_file():
        return True
    told = read_other_store(
        creator,
        partial(_results_told, child=hand_off.receiver),
        damaged=list,
        without="the results it was told of this work, which stays open",
    )
    return _owed_in(hand_off, workspace, told)


def _results_told(creator: sqlite3.Connection, child: ContextId) -> list[float]:
    """When the creator was told a result of this child."""

    return [
        float(at)
        for at, data in creator.execute(
            "SELECT occurred_at, data_json FROM message_log WHERE name = ?",
            (_RESULT_DELIVERED,),
        )
        if json.loads(decode_payload_bytes(data)).get("context_id") == child
    ]


def _owed_in(
    hand_off: _HandOff, workspace: sqlite3.Connection, told: Sequence[float]
) -> bool:
    """A child owes its creator unless the creator was told its result and
    asked it nothing since.

    Both logs keep the rows the release wrote, whichever store was upgraded
    first.
    """

    if not told:
        return True
    endpoint = context_endpoint_id(hand_off.delegator)
    return any(
        json.loads(source).get("endpoint_id") == endpoint
        for (source,) in workspace.execute(
            "SELECT source FROM message_log WHERE name = ? AND occurred_at > ?",
            (MESSAGE_POSTED, max(told)),
        )
    )


__all__ = ["delegate_open_hand_offs"]
