"""Move every object of a released Context store into a row of its own.

The transforms before this one leave each kind of object in the partition its
release kept it in, as JSON this build reads. Here each record is put through
its kind, in the order the object came to be: a reader asks for the row that
was put last.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator, Mapping

from perdura.abi.execution.syscall import CodeRunOperationOrigin
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.context import rows as kinds
from perdura.kernel.context.code_run_state import (
    CodeGoalRevision,
    NamespaceView,
    NamespaceWriter,
)
from perdura.kernel.context.events.models import CommandTotals
from perdura.kernel.context.events.released_commands import command_end
from perdura.kernel.context.events.source_failure import (
    EVENT_SOURCE_RESTORED,
    EVENT_SOURCE_UNAVAILABLE,
    SourceIdentity,
    SourceKind,
    UnavailableSource,
)
from perdura.kernel.context.message_migrations import CONTEXT_MESSAGE_MIGRATIONS
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.context.work.messages import WORK_CANCELLED, WORK_COMPLETED
from perdura.kernel.context.work.models import WorkCancelled, WorkCompleted
from perdura.kernel.context.work.result_rows import (
    latest_version,
    store_publication,
    store_version,
)
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.messaging.rows import RowReader, StoredKind
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.messages import SYSCALL_EXECUTION_STARTED
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter

from ..object_rows import SQLiteRows
from ..payload_bytes import decode_payload_bytes
from .context_entries import write_context_entries
from .message_replies import with_unreached_author
from .namespace_owner import names_in_generation, store_directory
from .request_sources import with_request_source
from .stored_records import (
    RELEASED_TABLES,
    ReleasedOwner,
    StoredJson,
    drop_partition,
    released_owner,
    released_records,
)

_LEGACY = "context.legacy_execution"
# The kinds whose records are written as they stand, with the partitions that
# held them, in the order their rows are put.
_COPIED = {
    "context": "context.metadata",
    "settings": "context.settings",
    "plugin_binding": "context.plugin_binding",
    "plugin_configuration": "context.plugin_configuration",
    "plugin_disablement": "context.plugin_disablement",
    "secret_binding": "context.secret_binding",  # pragma: allowlist secret
    "secret_disablement": "context.secret_disablement",  # pragma: allowlist secret
    "permission_rule": "context.permission_rule",
    "resource_grant": "context.resource_grant",
    "workspace_grants": "context.workspace_grants",
    "namespace": "context.namespace_head",
    "endpoint": "context.communication_endpoint",
    "channel": "context.communication_channel",
    "membership": "context.communication_membership",
    "message": "context.communication_message",
    "configuration": "context.run_configuration",
    "inference": "context.inference_admission",
    "turn": "context.inference_turn",
    "code_run_settlement": "context.code_run_settled",
    "code_run_record": "context.code_run_record",
    "code_run_archive": "context.code_run_archive",
    "subscription": "context.event_subscription",
    "event_action": "context.event_action",
    "event_occurrence": "context.event_occurrence",
    "resource": "context.resource",
    "resource_export": "context.resource_export",
    "reference": "context.reference",
    "grounded_write_version": "context.grounded_write_version",
    "value": "context.history_blob",
    # The hand-offs a released Agent left open, as `delegate_open_hand_offs` says.
    "delegation": "context.delegation",
}
# Every Operation in the order it was asked for, and the ones still open again.
_OPERATIONS = "context.operation"
_OPEN_OPERATIONS = "context.current_operation"
# What a new Host reads from its installed definitions instead.
_DEFINITION_PINS = "context.definition_pin"
# Each subscription holds the time of its schedules, as
# `retire_waits_and_event_actions` wrote it there.
_SCHEDULES = "context.schedule"
_WORK_ENDS: Mapping[MessageName, type[WorkCompleted | WorkCancelled]] = {
    WORK_COMPLETED: WorkCompleted,
    WORK_CANCELLED: WorkCancelled,
}
_WORK_EVENTS = ("work.created", "work.started", *_WORK_ENDS)
_FACT = TypeAdapter(dict[str, JsonValue])


class _Claim(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: str


class _Input(BaseModel):
    """What places one input among the others and says who holds it."""

    model_config = ConfigDict(frozen=True)

    position: int
    claimed_by: _Claim | None = None


class _Numbered(BaseModel):
    model_config = ConfigDict(frozen=True)

    seq: int


class _WorkRef(BaseModel):
    model_config = ConfigDict(frozen=True)

    work_item_id: str


class _Rows:
    """Puts rows through their kinds, and never two under one key."""

    def __init__(self, store: SQLiteRows, owner: ReleasedOwner) -> None:
        self._store = store
        self._owner = owner
        self.read = RowReader(store)

    def put[RowT: BaseModel](self, kind: StoredKind[RowT], body: StoredJson) -> RowT:
        row = kind.parse(json.dumps(body))
        self.put_row(row)
        return row

    def put_row(self, row: BaseModel) -> None:
        kind = kinds.CONTEXT_KINDS.of(row)
        key = kind.key(row)
        if self._store.get(kind.name, key) is not None:
            raise ValueError(
                f"Two released records are one object; kind={kind.name!r} key={key!r}"
            )
        ContextTransaction(self._store, self._owner.position).put(row)


def _facts(
    connection: sqlite3.Connection, names: Iterable[str]
) -> Iterator[tuple[int, str, float, dict[str, JsonValue]]]:
    """The log facts of these names in log order: position, name, time, payload."""

    for position, name, at, payload in connection.execute(
        "SELECT seq, name, occurred_at, data_json FROM message_log "
        "WHERE name IN (SELECT value FROM json_each(?)) ORDER BY seq",
        (json.dumps(tuple(names)),),
    ):
        yield position, name, at, _FACT.validate_json(decode_payload_bytes(payload))


def _work_clocks(connection: sqlite3.Connection) -> Mapping[str, StoredJson]:
    """When the facts of each WorkItem were committed."""

    clocks: dict[str, dict[str, JsonValue]] = {}
    for position, name, at, fact in _facts(connection, (*_WORK_EVENTS, "work.updated")):
        work = fact["work_item"] if name == "work.created" else fact
        clock = clocks.setdefault(_WorkRef.model_validate(work).work_item_id, {})
        clock |= {"updated_at": at, "position": position}
        if name == "work.created":
            clock["created_at"] = at
        if name in _WORK_ENDS:
            clock["terminal_at"] = at
        if name in _WORK_EVENTS:
            events = clock.get("events")
            clock["events"] = [*(events if isinstance(events, list) else ()), at]
    return clocks


def _file_events_unavailable(connection: sqlite3.Connection) -> bool:
    """Whether the latest fact about the file events says they are unavailable."""

    unavailable = False
    for _position, name, _at, fact in _facts(
        connection, (EVENT_SOURCE_UNAVAILABLE, EVENT_SOURCE_RESTORED)
    ):
        source = SourceIdentity.model_validate(fact["source"])
        if source.kind is SourceKind.FILE_EVENTS:
            unavailable = name == EVENT_SOURCE_UNAVAILABLE
    return unavailable


def _work_ends(
    connection: sqlite3.Connection, context_id: ContextId
) -> Iterator[WorkTerminal]:
    """How each WorkItem ended, each time, as the facts say it."""

    for position, message_id, name, at, version, payload in connection.execute(
        "SELECT seq, message_id, name, occurred_at, schema_version, data_json "
        "FROM message_log WHERE name IN (?, ?) ORDER BY seq",
        tuple(_WORK_ENDS),
    ):
        body = _FACT.validate_json(decode_payload_bytes(payload))
        migration = CONTEXT_MESSAGE_MIGRATIONS.get(name)
        if migration is not None:
            body = migration.migrate_from(
                body, from_version=SchemaVersion(version)
            ).payload
        yield WorkTerminal.from_fact(
            context_id=context_id,
            position=LogPosition(position),
            message_id=MessageId(message_id),
            occurred_at=OccurredAt(at),
            fact=_WORK_ENDS[name].model_validate(body),
        )


def _work_item(body: StoredJson, clock: StoredJson | None) -> StoredJson:
    """The item, with when its facts were committed. Its end says how it ended."""

    kept = {
        name: value for name, value in body.items() if name != "cancellation_outcome"
    }
    return kept if clock is None else {**kept, "clock": dict(clock)}


def _goal_revision(connection: sqlite3.Connection) -> int:
    """How often the instructions were revised; early releases called them goal."""

    return sum(
        fact.get("previous_instructions", fact.get("previous_goal")) is not None
        for _position, _name, _at, fact in _facts(
            connection, ("context.metadata_changed",)
        )
    )


def _last_cancel(connection: sqlite3.Connection) -> int:
    """The control revision of the latest cancel, 0 when there was none."""

    return max(
        (
            revision
            for revision, (_position, _name, _at, fact) in enumerate(
                _facts(connection, ("context.controlled",)), start=1
            )
            if fact["action"] == "cancel"
        ),
        default=0,
    )


def _operations(connection: sqlite3.Connection) -> Iterator[StoredJson]:
    """Every Operation once, as the open ones say it now."""

    still_open = {
        record.key: record.fields
        for record in released_records(connection, _OPEN_OPERATIONS)
    }
    for record in tuple(released_records(connection, _OPERATIONS)):
        yield _report_said_once(still_open.pop(record.key, record.fields))
    yield from still_open.values()


def _report_said_once(operation: StoredJson) -> StoredJson:
    """A Tool's recorded report without the argument its end repeats."""

    request = operation["request"]
    if (
        not isinstance(request, dict)
        or request.get("name") != TOOL_OUTCOME_SYSCALL
        or operation.get("outcome") is None
    ):
        return operation
    return {**operation, "request": {**request, "arguments": {}}}


def _starts(connection: sqlite3.Connection) -> Mapping[str, float]:
    """When each call last left for its effect, as the log says it."""

    return {
        str(fact["operation_id"]): at
        for _position, _name, at, fact in _facts(
            connection, (SYSCALL_EXECUTION_STARTED,)
        )
    }


def _with_its_limit(operation: StoredJson) -> StoredJson:
    """The limit stated for a call: a release counted its deadline from the request."""

    deadline, requested = operation.get("deadline_at"), operation["requested_at"]
    if deadline is None:
        return operation
    if not isinstance(deadline, int | float) or not isinstance(requested, int | float):
        raise ValueError("A released call states its times as numbers")
    return {**operation, "limit_seconds": deadline - requested}


def _inputs(connection: sqlite3.Connection) -> Iterator[StoredJson]:
    """Every input in the order it arrived; a settled one has ended."""

    held: list[tuple[int, StoredJson]] = []
    for partition, ended in (
        ("context.inbox_settled", True),
        ("context.inbox_entry", False),
    ):
        for record in released_records(connection, partition):
            entry = _Input.model_validate_json(record.body)
            claim = entry.claimed_by
            if not ended and claim is not None and claim.kind == "run":
                raise ValueError(
                    f"A retired Run still holds an input; key={record.key!r}"
                )
            fields = record.fields
            held.append(
                (entry.position, {**fields, "ended": True} if ended else fields)
            )
    for _position, body in sorted(held, key=lambda item: item[0]):
        yield body


def _results(connection: sqlite3.Connection, kind: str) -> Iterator[StoredJson]:
    """The results of WorkItems and of goals, in the order they were made."""

    held = [
        *released_records(connection, f"context.work_{kind}"),
        *(
            record
            for record in released_records(connection, _LEGACY)
            if record.key.startswith(f"goal_{kind}\0")
        ),
    ]
    for record in sorted(
        held, key=lambda item: _Numbered.model_validate_json(item.body).seq
    ):
        yield record.fields


def _namespace_view(
    connection: sqlite3.Connection, context_id: ContextId, rows: RowReader
) -> NamespaceView | None:
    """The names the Agent holds, as the release last showed them to it.

    The saved names state their writers by Step, and so does what the sandbox
    says of them after it restored them.
    """

    head = rows.get(kinds.NAMESPACE, "singleton")
    if head is None or head.code_run_claim_id is None:
        return None
    observation = names_in_generation(
        store_directory(connection), context_id, head.generation
    )
    if observation is None:
        return None
    steps = {
        *(item.last_changed_step_id for item in observation.variables),
        *(item.last_modified_step_id for item in observation.functions),
    }
    return NamespaceView(
        claim_id=head.code_run_claim_id,
        observation=observation.model_dump(mode="json"),
        writers=tuple(
            NamespaceWriter(claim_id=MessageId(step), code_run_id=record.code_run_id)
            for step in sorted(str(step) for step in steps if step is not None)
            if (record := rows.get(kinds.CODE_RUN_RECORD, step)) is not None
        ),
    )


def _require_all_read(connection: sqlite3.Connection, read: frozenset[str]) -> None:
    """Refuse a store that holds a record no row was written for."""

    left = [
        f"{partition}:{key.partition(chr(0))[0]}" if partition == _LEGACY else partition
        for partition, key in connection.execute(
            "SELECT partition, record_key FROM actor_state_record"
        )
        if partition not in read
        and not (partition == _LEGACY and key.startswith("goal_result_"))
    ]
    if left:
        raise ValueError(
            f"A released Context store holds records no row says; {sorted(set(left))!r}"
        )


def _command_totals(
    tx: ContextTransaction, calls: Mapping[MessageId, list[NativeOperationRecord]]
) -> None:
    totals: dict[str, CommandTotals] = {}
    for firing in tx.all(kinds.EVENT_OCCURRENCE):
        if firing.command_selected is None or firing.waits:
            continue
        key = str(firing.subscription_id)
        prior = totals.get(key, CommandTotals())
        commands = calls.get(firing.message_id)
        if not commands:
            totals[key] = prior.skipped_one()
            continue
        command = commands[0]
        status, _ = command_end(command)
        value = None if command.result is None else command.result.value
        code = value.get("exit_code") if isinstance(value, dict) else None
        duration = None
        if command.started_at is not None and command.terminal_at is not None:
            duration = (command.terminal_at - command.started_at) * 1000
        totals[key] = prior.ended(
            firing.occurred_at,
            status,
            duration,
            code if isinstance(code, int) else None,
        )
    for key, total in totals.items():
        record = tx.get(kinds.SUBSCRIPTION, key)
        if record is not None:
            tx.put(record.model_copy(update={"commands": total}))


def write_context_rows(connection: sqlite3.Connection) -> None:
    """Write each record as a row, then drop the tables that held it."""

    owner = released_owner(connection)
    if owner is None or owner.scope != "context":
        return
    drop_partition(connection, _DEFINITION_PINS)
    drop_partition(connection, _SCHEDULES)
    _require_all_read(
        connection,
        frozenset(_COPIED.values())
        | {
            _OPERATIONS,
            _OPEN_OPERATIONS,
            "context.inbox_entry",
            "context.inbox_settled",
            "context.communication_read_cursor",
            "context.work_item",
            "context.work_result_version",
            "context.work_result_publication",
        },
    )
    rows = _Rows(SQLiteRows(connection, owner.position), owner)

    for name, partition in _COPIED.items():
        for record in tuple(released_records(connection, partition)):
            fields = record.fields
            if name == kinds.CONTEXT.name:
                fields = {**fields, "last_cancel_revision": _last_cancel(connection)}
            if name == kinds.MESSAGE.name:
                fields = with_unreached_author(fields)
            rows.put(kinds.CONTEXT_KINDS.named(name), fields)
    view = _namespace_view(connection, ContextId(owner.owner_id), rows.read)
    if view is not None:
        rows.put_row(view)
    if _file_events_unavailable(connection):
        rows.put_row(UnavailableSource(kind=SourceKind.FILE_EVENTS))
    calls: dict[MessageId, list[NativeOperationRecord]] = {}
    starts = _starts(connection)
    for body in _operations(connection):
        started_at = starts.get(str(body["operation_id"]))
        call = rows.put(
            kinds.OPERATION, {**_with_its_limit(body), "started_at": started_at}
        )
        if isinstance(call.origin, CodeRunOperationOrigin):
            calls.setdefault(call.origin.claim_message_id, []).append(call)
    revision = _goal_revision(connection)
    if revision:
        rows.put_row(CodeGoalRevision(value=revision))
    for body in _inputs(connection):
        rows.put(kinds.INPUT, with_request_source(body))
    for record in tuple(
        released_records(connection, "context.communication_read_cursor")
    ):
        rows.put(
            kinds.READ_CURSOR,
            {
                **record.fields,
                "through_index": rows.read.number(
                    kinds.MESSAGE, str(record.fields["through_message_id"])
                ),
            },
        )
    clocks = _work_clocks(connection)
    for record in tuple(released_records(connection, "context.work_item")):
        rows.put(kinds.WORK_ITEM, _work_item(record.fields, clocks.get(record.key)))
    for end in _work_ends(connection, ContextId(owner.owner_id)):
        rows.put_row(end)
    tx = ContextTransaction(SQLiteRows(connection, owner.position), owner.position)
    _command_totals(tx, calls)
    for body in _results(connection, "result_version"):
        version = kinds.RESULT_VERSION.parse(json.dumps(body))
        store_version(tx, version, latest_version(tx, version.version.file.path))
    for body in _results(connection, "result_publication"):
        store_publication(tx, kinds.RESULT_PUBLICATION.parse(json.dumps(body)))
    write_context_entries(
        tx,
        calls,
        connection,
    )
    for table in RELEASED_TABLES:
        connection.execute(f"DROP TABLE {table}")


__all__ = ["write_context_rows"]
