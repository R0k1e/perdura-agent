"""The facts of one store on one connection, inside its open transaction."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from functools import partial
from math import isfinite
from pathlib import Path

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.context.archived_code_run import ArchivedCodeRun, ArchivedTurn
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.change_views import (
    context_change_slot,
    context_change_views,
)
from perdura.kernel.context.code_run_definitions import CODE_RUN_NAMESPACE_OBSERVED
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    CodeRunSettled,
    NamespaceChange,
)
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.inference_prompt_record import (
    INFERENCE_PROMPT_RECORDED,
    InferencePromptRecorded,
)
from perdura.kernel.context.message_migrations import (
    context_message_version,
    is_retired_fact,
    may_be_retired_fact,
)
from perdura.kernel.context.namespace_rows import NAMESPACE_INTERVAL, NamespaceWindow
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.unread_configuration import UnreadRunConfiguration
from perdura.kernel.context.work.messages import (
    WORK_COMPLETED,
    WORK_CREATED,
    WORK_STARTED,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.message_log import (
    MessageLogCapabilityUnavailable,
    MessageLogPage,
    MessageLogValidationFailed,
    MessageTimeKey,
    PositionedMessage,
)
from perdura.kernel.messaging.projected_identity import projected_slot
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.run.exit_receipts import EXIT_RECEIPT_FIELDS, step_exit_receipt
from perdura.kernel.run.idle import run_idle_view
from perdura.kernel.run.messages import (
    RUN_IDLE,
    STEP_EXIT_RECORDED,
    StepExitRecorded,
)
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES, SYSCALL_REQUESTED
from perdura.kernel.syscall.readiness import terminal_readiness
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    SchemaVersion,
)

from .codec import (
    StoredRow,
    decode_stored_message,
    stored_row,
)
from .object_rows import SQLiteRows
from .payload_bytes import decode_payload_bytes
from .prompt_sections import hydrate_prompt_sections_on
from .schema import NAMED_TIME_INDEX
from .step_observations import (
    RetainedStepCapture,
    StepRequest,
    hydrate_step_exit,
    step_window,
)

# The facts that also state each of these names.
LOGICAL_NAME_ANCHORS = {
    **{name: (STEP_EXIT_RECORDED,) for name in (*EXIT_RECEIPT_FIELDS, RUN_IDLE)},
    HANDLE_READY: (HANDLE_READY, *CALL_END_MESSAGE_NAMES),
    CONTEXT_CHANGED: (
        CONTEXT_CHANGED,
        WORK_CREATED,
        WORK_STARTED,
        WORK_COMPLETED,
    ),
}


def _named_views(
    name: MessageName, row: StoredRow, fact: PositionedMessage
) -> MessageLogPage:
    if fact[2].meta.name == name:
        return (fact,)
    position, _, message = fact
    if name == CONTEXT_CHANGED:
        return tuple(
            _positioned_view(position, notice)
            for notice in context_change_views(message)
        )
    if name == HANDLE_READY:
        ready = terminal_readiness(message)
        return () if ready is None else (_positioned_view(position, ready),)
    view = _positioned_exit_view(name, row, fact)
    return () if view is None else (view,)


def _positioned_view(position: LogPosition, view: Message) -> PositionedMessage:
    """A view is built in its own current shape, whatever its anchor's version."""

    return position, context_message_version(view.meta.name), view


def _view_index(message: Message) -> int:
    slot = projected_slot(message.meta.id)
    return 0 if slot is None else slot[2]


def _may_hold_named_view(row: StoredRow, name: MessageName) -> bool:
    if row.name == name:
        return True
    if name == CONTEXT_CHANGED:
        field = "context_change"
    elif name == HANDLE_READY:
        field = "handle_ready"
    else:
        field = "idle" if name == RUN_IDLE else EXIT_RECEIPT_FIELDS[name]
    return bool(json.loads(row.data_json).get(field))


def _positioned_idle(
    anchor: StoredRow, positioned: PositionedMessage
) -> PositionedMessage | None:
    idle = run_idle_view(positioned[2])
    if idle is None:
        return None
    tail = LogPosition(anchor.seq + anchor.batch_size - anchor.batch_index - 1)
    return _positioned_view(tail, idle)


def _run_configuration_on(
    connection: sqlite3.Connection,
    cache: dict[str, ResolvedContext],
    reference: RunConfigurationRef,
) -> ResolvedContext:
    """The configuration a logged Run names, from the rows of its Context."""

    if reference.sha256 not in cache:
        rows = RowReader(SQLiteRows(connection, LogPosition(0)))
        cache[reference.sha256] = kept_configuration(rows, reference)
    return cache[reference.sha256]


def holds_retired_fact(row: StoredRow) -> bool:
    """Whether a row states only a retired mechanism, so only raw history reads it."""

    return may_be_retired_fact(row.name) and is_retired_fact(
        row.name, json.loads(row.data_json)
    )


def _physical_message_id(message_id: MessageId) -> MessageId:
    slot = projected_slot(message_id)
    return slot[0] if slot is not None else message_id


def _requested_message(
    message_id: MessageId, row: StoredRow, fact: PositionedMessage
) -> PositionedMessage | None:
    slot = projected_slot(message_id)
    if slot is None:
        return fact
    _, kind, ordinal = slot
    if kind == "context_change":
        notice = context_change_slot(fact[2], ordinal)
        return None if notice is None else _positioned_view(fact[0], notice)
    if ordinal != 0:
        return None
    if kind == "handle_ready":
        readiness = terminal_readiness(fact[2])
        return None if readiness is None else _positioned_view(fact[0], readiness)
    if kind == "idle":
        return _positioned_idle(row, fact)
    for name, field in EXIT_RECEIPT_FIELDS.items():
        if field == kind:
            return _positioned_exit_view(name, row, fact)
    return None


def _positioned_exit_view(
    name: MessageName, row: StoredRow, fact: PositionedMessage
) -> PositionedMessage | None:
    if name == RUN_IDLE:
        return _positioned_idle(row, fact)
    view = step_exit_receipt(fact[2], name)
    return None if view is None else _positioned_view(fact[0], view)


def require_page_limit(limit: int) -> None:
    if limit < 1:
        raise MessageLogValidationFailed(
            location="SQLiteMessageLog.read",
            reason="invalid_page_limit",
            context=f"limit={limit}",
        )


class StoredFacts:
    """Reads the log beside the rows of the same store, at the same position."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        path: Path,
        definitions: EffectiveMessageDefinitionRegistry,
        scope: MessageScope,
        owner_database: Path | None = None,
    ) -> None:
        self._connection = connection
        self._path = path
        self._definitions = definitions
        self._scope = scope
        self._owner_database = owner_database

    def _stored(self, raw_row: sqlite3.Row | tuple[object, ...]) -> StoredRow:
        return stored_row(raw_row, path=self._path, scope=self._scope)

    def _archived_request(self, archive: ArchivedCodeRun) -> StepRequest | None:
        identity = archive.request_message_id
        if identity is None:
            return None
        row = self._connection.execute(
            "SELECT data_json FROM message_log WHERE message_id = ? AND name = ?",
            (identity, SYSCALL_REQUESTED),
        ).fetchone()
        if row is None:
            return None
        payload = json.loads(decode_payload_bytes(row[0]))
        if payload.get("prompt") is None:
            return None
        request = StepRequest.model_validate(payload)
        return request if request.step_id == archive.code_run_id else None

    def archived_turn(self, archive: ArchivedCodeRun) -> ArchivedTurn | None:
        request = self._archived_request(archive)
        return None if request is None else request.turn

    def message(self, message_id: MessageId) -> PositionedMessage | None:
        return self.messages((message_id,)).get(message_id)

    def namespace_changes(
        self, settlement: MessageId
    ) -> tuple[tuple[CodeRunId, NamespaceChange], ...]:
        """Read the target and its predecessor from one indexed, bounded window."""

        changes = []
        for event, ending in self._connection.execute(
            """SELECT change.data_json, settled.data_json
               FROM message_log AS change
               JOIN message_log AS settled ON settled.message_id = change.caused_by
               WHERE change.name = ? AND change.seq <= (
                   SELECT seq FROM message_log WHERE caused_by = ? AND name = ?
               )
               ORDER BY change.seq DESC LIMIT ?""",
            (
                CODE_RUN_NAMESPACE_OBSERVED,
                settlement,
                CODE_RUN_NAMESPACE_OBSERVED,
                NAMESPACE_INTERVAL + 1,
            ),
        ):
            change = NamespaceChange.model_validate_json(decode_payload_bytes(event))
            ended = CodeRunSettled.model_validate_json(decode_payload_bytes(ending))
            changes.append((ended.code_run_id, change))
            if len(changes) > 1 and change.checkpoint is not None:
                break
        if len(changes) > NAMESPACE_INTERVAL and changes[-1][1].checkpoint is None:
            return ()
        return tuple(reversed(changes))

    def step_namespace(
        self, archive: ArchivedCodeRun, settled: MessageId
    ) -> NamespaceWindow | None:
        """Compare the archived Step's own request and its recorded exit."""

        request = self._archived_request(archive)
        if request is None:
            return None
        ending = self._connection.execute(
            "SELECT * FROM message_log WHERE name = ? AND message_id = ?",
            (STEP_EXIT_RECORDED, settled),
        ).fetchone()
        if ending is None:
            return None
        exit = self.decode(
            self._stored(ending), configuration_cache=None, step_cache={}
        ).data
        if not isinstance(exit, StepExitRecorded):
            raise TypeError("Expected a Step exit")
        return step_window(request, exit)

    def prompt_sections(
        self, ids: tuple[MessageId, ...]
    ) -> dict[MessageId, dict[str, int]]:
        """Read the cuts without loading the provider text from its content store."""

        sections = {}
        for raw in self._connection.execute(
            "SELECT * FROM message_log WHERE message_id IN "
            "(SELECT value FROM json_each(?)) AND name = ?",
            (json.dumps(ids), INFERENCE_PROMPT_RECORDED),
        ):
            row = self._stored(raw)
            request = InferencePromptRecorded.model_validate_json(row.data_json)
            if request.parts is not None:
                sections[MessageId(row.message_id)] = dict(request.parts.sections)
        return sections

    def messages(
        self, message_ids: tuple[MessageId, ...]
    ) -> Mapping[MessageId, PositionedMessage]:
        requested: dict[MessageId, set[MessageId]] = {}
        for message_id in message_ids:
            requested.setdefault(_physical_message_id(message_id), set()).add(
                message_id
            )
        resolved: dict[MessageId, PositionedMessage] = {}
        configurations: dict[str, ResolvedContext] = {}
        steps: dict[MessageId, RetainedStepCapture] = {}
        for row in map(
            self._stored,
            self._connection.execute(
                "SELECT * FROM message_log WHERE message_id IN "
                "(SELECT value FROM json_each(?))",
                (json.dumps(tuple(requested)),),
            ).fetchall(),
        ):
            if holds_retired_fact(row):
                continue
            positioned = self._positioned(row, configurations, steps)
            for message_id in requested[positioned[2].meta.id]:
                fact = _requested_message(message_id, row, positioned)
                if fact is not None:
                    resolved[message_id] = fact
        return resolved

    def positions(
        self, message_ids: tuple[MessageId, ...], *, through: LogPosition
    ) -> dict[MessageId, int]:
        anchors = {identity: _physical_message_id(identity) for identity in message_ids}
        found = {
            MessageId(str(identity)): int(position)
            for identity, position in self._connection.execute(
                "SELECT message_id, seq FROM message_log WHERE seq <= ? "
                "AND message_id IN (SELECT value FROM json_each(?))",
                (through, json.dumps(tuple(dict.fromkeys(anchors.values())))),
            ).fetchall()
        }
        return {
            identity: found[anchor]
            for identity, anchor in anchors.items()
            if anchor in found
        }

    def after(self, position: LogPosition, limit: int) -> MessageLogPage:
        return self._page(
            "SELECT * FROM message_log WHERE seq > ? ORDER BY seq LIMIT ?",
            (),
            after=position,
            limit=limit,
        )

    def named_after(
        self,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
        after_subposition: int | None = None,
    ) -> MessageLogPage:
        if name in LOGICAL_NAME_ANCHORS:
            return self._named_views(
                name, limit=limit, after=after, after_subposition=after_subposition
            )
        return self._page(
            "SELECT * FROM message_log WHERE name = ? AND seq > ? ORDER BY seq LIMIT ?",
            (name,),
            after=after,
            limit=limit,
        )

    def _page(
        self, sql: str, asked: tuple[object, ...], *, after: LogPosition, limit: int
    ) -> MessageLogPage:
        """Fill one page in log order, passing over retired facts.

        A page shorter than its limit means the log has no more rows, so rows
        with no current form are replaced by the ones after them.
        """

        page: list[PositionedMessage] = []
        while True:
            wanted = limit - len(page)
            raw_rows = self._connection.execute(sql, (*asked, after, wanted)).fetchall()
            page.extend(self.decoded(raw_rows))
            if len(page) == limit or len(raw_rows) < wanted:
                return tuple(page)
            after = LogPosition(self._stored(raw_rows[-1]).seq)

    def _named_views(
        self,
        name: MessageName,
        *,
        limit: int,
        after: LogPosition | None = None,
        after_subposition: int | None = None,
        high_water: LogPosition | None = None,
        before: MessageTimeKey | None = None,
        not_before: OccurredAt | None = None,
    ) -> MessageLogPage:
        timeline = high_water is not None
        sequence = "seq + batch_size - batch_index - 1" if name == RUN_IDLE else "seq"
        parameters: list[object] = [json.dumps(LOGICAL_NAME_ANCHORS[name])]
        if timeline:
            filters = f"AND {sequence} <= ? AND occurred_at >= ?"
            parameters.extend((high_water, -1.0 if not_before is None else not_before))
            if before is not None:
                compare = "<" if before.subposition is None else "<="
                filters += f" AND (occurred_at < ? OR (occurred_at = ? AND {sequence} {compare} ?))"
                parameters.extend(
                    (before.occurred_at, before.occurred_at, before.sequence)
                )
            order = "occurred_at DESC, seq DESC"
        else:
            compare = ">" if after_subposition is None else ">="
            filters = f"AND {sequence} {compare} ?"
            parameters.append(0 if after is None else after)
            order = "seq"
        # Comparators, expressions and order are closed fragments above.
        # Context, time and cursor values are all bound parameters.
        sql = " ".join(
            (
                "SELECT * FROM message_log WHERE name IN (SELECT value FROM json_each(?))",
                filters,
                "ORDER BY",
                order,
            )
        )
        cursor = self._connection.execute(sql, parameters)
        result: list[PositionedMessage] = []
        configurations: dict[str, ResolvedContext] = {}
        steps: dict[MessageId, RetainedStepCapture] = {}
        try:
            for raw in cursor:
                row = self._stored(raw)
                if not _may_hold_named_view(row, name) or holds_retired_fact(row):
                    continue
                fact = self._positioned(row, configurations, steps)
                views = _named_views(name, row, fact)
                for position, schema, view in reversed(views) if timeline else views:
                    if (
                        before is not None
                        and before.subposition is not None
                        and (
                            view.meta.at == before.occurred_at
                            and position == before.sequence
                            and _view_index(view) >= before.subposition
                        )
                    ):
                        continue
                    if (
                        after_subposition is not None
                        and position == after
                        and _view_index(view) <= after_subposition
                    ):
                        continue
                    result.append((position, schema, view))
                    if len(result) == limit:
                        return tuple(result)
        finally:
            cursor.close()
        return tuple(result)

    def named_before_time(
        self,
        name: MessageName,
        *,
        high_water: LogPosition,
        before: MessageTimeKey | None,
        limit: int,
        not_before: OccurredAt | None = None,
    ) -> MessageLogPage:
        if not_before is not None and (
            isinstance(not_before, bool)
            or not isinstance(not_before, (int, float))
            or not isfinite(not_before)
            or not_before < 0
        ):
            raise MessageLogValidationFailed(
                location="SQLiteMessageLog.read_named_before_time",
                reason="invalid_time_bound",
                context=f"not_before={not_before!r}",
            )
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise MessageLogValidationFailed(
                location="SQLiteMessageLog.read_named_before_time",
                reason="invalid_page_limit",
                context=f"limit={limit!r}",
            )
        require_page_limit(limit)
        if (
            isinstance(high_water, bool)
            or not isinstance(high_water, int)
            or high_water < 0
        ):
            raise MessageLogValidationFailed(
                location="SQLiteMessageLog.read_named_before_time",
                reason="invalid_high_water",
                context=f"high_water={high_water!r}",
            )
        if before is not None and not isinstance(before, MessageTimeKey):
            raise MessageLogValidationFailed(
                location="SQLiteMessageLog.read_named_before_time",
                reason="invalid_time_key",
                context=f"before={before!r}",
            )
        index = NAMED_TIME_INDEX
        # These fragments come from the closed storage schema. All read
        # parameters continue to be bound below.
        select = " ".join(
            (
                "SELECT * FROM message_log INDEXED BY",
                index,
                "WHERE name = ? AND ",
            )
        )
        if name in LOGICAL_NAME_ANCHORS:
            return self._named_views(
                name,
                limit=limit,
                high_water=high_water,
                before=before,
                not_before=not_before,
            )
        if (
            self._connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name = ?",
                (index,),
            ).fetchone()
            is None
        ):
            raise MessageLogCapabilityUnavailable(
                location="SQLiteMessageLog.read_named_before_time",
                path=self._path,
                capability="named_time_read",
            )
        lower = -1.0 if not_before is None else float(not_before)
        if before is None:
            sql = (
                f"{select}occurred_at >= ? AND seq <= ? "
                "ORDER BY occurred_at DESC, seq DESC LIMIT ?"
            )
            parameters: tuple[object, ...] = (name, lower, high_water, limit)
        else:
            sql = (
                f"{select}occurred_at = ? AND seq < ? AND seq <= ? "
                "AND occurred_at >= ? "
                "UNION ALL "
                f"{select}occurred_at < ? AND occurred_at >= ? "
                "AND seq <= ? "
                "ORDER BY occurred_at DESC, seq DESC LIMIT ?"
            )
            parameters = (
                name,
                before.occurred_at,
                before.sequence,
                high_water,
                lower,
                name,
                before.occurred_at,
                lower,
                high_water,
                limit,
            )
        return self.decoded(self._connection.execute(sql, parameters).fetchall())

    def decoded(
        self, raw_rows: Iterable[sqlite3.Row | tuple[object, ...]]
    ) -> MessageLogPage:
        """These rows as facts, without those only the raw history reads."""

        configurations: dict[str, ResolvedContext] = {}
        steps: dict[MessageId, RetainedStepCapture] = {}
        return tuple(
            self._positioned(row, configurations, steps)
            for row in map(self._stored, raw_rows)
            if not holds_retired_fact(row)
        )

    def _positioned(
        self,
        row: StoredRow,
        configurations: dict[str, ResolvedContext],
        steps: dict[MessageId, RetainedStepCapture],
    ) -> PositionedMessage:
        return (
            LogPosition(row.seq),
            SchemaVersion(row.schema_version),
            self.decode(row, configuration_cache=configurations, step_cache=steps),
        )

    def decode(
        self,
        row: StoredRow,
        *,
        configuration_cache: dict[str, ResolvedContext] | None,
        step_cache: dict[MessageId, RetainedStepCapture],
    ) -> Message:
        """One retained Message; without a cache its configuration stays unread."""

        return decode_stored_message(
            row,
            path=self._path,
            scope=self._scope,
            definitions=self._definitions,
            owner_database=self._owner_database,
            step_exit=lambda stored: hydrate_step_exit(
                self._connection,
                stored,
                position=row.seq,
                identity=MessageId(row.message_id),
                cache=step_cache,
            ),
            prompt_sections=partial(hydrate_prompt_sections_on, self._connection),
            run_configuration=(
                lambda reference: UnreadRunConfiguration.named(
                    reference.sha256, reference.size
                )
            )
            if configuration_cache is None
            else partial(_run_configuration_on, self._connection, configuration_cache),
        )


__all__ = [
    "LOGICAL_NAME_ANCHORS",
    "StoredFacts",
    "holds_retired_fact",
    "require_page_limit",
]
