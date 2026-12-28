"""One Context store file on which row Commands run as the owner runs them."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.archived_code_run import ArchivedCodeRun, ArchivedTurn
from perdura.kernel.context.code_run_state import CodeRunId, NamespaceChange
from perdura.kernel.context.interrupted_request import OpenModelRequest
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.namespace_rows import NamespaceWindow
from perdura.kernel.context.reads import ContextFacts, ContextRows
from perdura.kernel.context.rows import CONTEXT_KINDS, ContextTransaction
from perdura.kernel.context.settings_commands import (
    CONTEXT_SETTINGS_CHANGED,
    ContextSettingsChanged,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.kernel.messaging.message_log import (
    MessageLogPage,
    MessageTimeKey,
    PositionedMessage,
)
from perdura.kernel.messaging.row_commands import (
    CommittedCommand,
    RowCommand,
    execute_command,
    row_command,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import BaseModel, ConfigDict

from helpers.context_definitions import context_message_registry

CONTEXT = ContextId("context-1")
SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:rows"),
)
_DEFINITIONS = context_message_registry()
_STEP = CommandName("test.step")


class _Step(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    number: int


class _StoredLog:
    """The log of a store, opened only for what is asked of it."""

    def __init__(self, store: ContextStore) -> None:
        self._store = store

    def _ask[AnswerT](self, question: Callable[[ContextFacts], AnswerT]) -> AnswerT:
        return read_context_rows(
            self._store.log.path,
            self._store.context_id,
            lambda rows: question(rows.facts),
            definitions=_DEFINITIONS,
        )

    def message(self, message_id: MessageId) -> PositionedMessage | None:
        return self._ask(lambda facts: facts.message(message_id))

    def archived_turn(self, archive: ArchivedCodeRun) -> ArchivedTurn | None:
        return self._ask(lambda facts: facts.archived_turn(archive))

    def namespace_changes(
        self, settlement: MessageId
    ) -> tuple[tuple[CodeRunId, NamespaceChange], ...]:
        return self._ask(lambda facts: facts.namespace_changes(settlement))

    def step_namespace(
        self, archive: ArchivedCodeRun, settled: MessageId
    ) -> NamespaceWindow | None:
        return self._ask(lambda facts: facts.step_namespace(archive, settled))

    def prompt_sections(
        self, ids: tuple[MessageId, ...]
    ) -> dict[MessageId, dict[str, int]]:
        return self._ask(lambda facts: facts.prompt_sections(ids))

    def positions(
        self, message_ids: tuple[MessageId, ...], *, through: LogPosition
    ) -> Mapping[MessageId, int]:
        return self._ask(lambda facts: facts.positions(message_ids, through=through))

    def named_before_time(
        self,
        name: MessageName,
        *,
        high_water: LogPosition,
        before: MessageTimeKey | None,
        limit: int,
        not_before: OccurredAt | None = None,
    ) -> MessageLogPage:
        return self._ask(
            lambda facts: facts.named_before_time(
                name,
                high_water=high_water,
                before=before,
                limit=limit,
                not_before=not_before,
            )
        )


class ContextStore:
    """A Context whose rows a test writes and reads through real commits."""

    def __init__(self, log: SQLiteMessageLog, context_id: ContextId = CONTEXT) -> None:
        self.log = log
        self.context_id = context_id
        self.position = LogPosition(0)

    async def run(
        self,
        commands: dict[CommandName, RowCommand[ContextTransaction]],
        name: CommandName,
        data: BaseModel,
        *,
        command_id: str,
        open_request: OpenModelRequest | None = None,
    ) -> CommittedCommand[ContextTransaction]:
        committed = await execute_command(
            self.log,
            commands,
            Command(command_id=CommandId(command_id), name=name, data=data),
            lambda rows, position, _command: ContextTransaction(
                rows, position, open_request=open_request
            ),
        )
        self.position = committed.receipt.last_position
        return committed

    async def step(self, write: Callable[[ContextTransaction], None]) -> None:
        """Commit what `write` does, beside one fact that says nothing of it."""

        number = int(self.position) + 1

        def stated(tx: ContextTransaction, data: _Step) -> None:
            write(tx)
            tx.fact(
                MessageId(f"step-{data.number}"),
                CONTEXT_SETTINGS_CHANGED,
                ContextSettingsChanged(
                    context_id=self.context_id,
                    expected_revision=0,
                    settings=ExecutionSettings(),
                ),
                at=OccurredAt(float(data.number)),
                source=SOURCE,
            )

        await self.run(
            {_STEP: row_command(_Step, stated)},
            _STEP,
            _Step(number=number),
            command_id=f"step-{number}",
        )

    async def read[ValueT](self, question: Callable[[ContextRows], ValueT]) -> ValueT:
        """Put one question to the Context, as its owner does."""

        return await self.log.read_rows(
            lambda rows, position: question(
                ContextRows(rows, position, facts=_StoredLog(self))
            )
        )

    async def everything(self) -> dict[str, tuple[BaseModel, ...]]:
        """Every row of the store, by the name of its kind."""

        return await self.read(
            lambda rows: {
                kind.name: held for kind in CONTEXT_KINDS if (held := rows.all(kind))
            }
        )


async def open_context_store(
    path: Path, *rows: BaseModel, context_id: ContextId = CONTEXT
) -> ContextStore:
    """A new store holding one open Context and these rows."""

    context = ContextMetadata(
        context_id=context_id,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        instructions="",
        opened_message_id=MessageId("opened"),
    )
    log = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=LogOwnerId(str(context_id)),
        first_rows=lambda rows: ContextTransaction(rows, LogPosition(0)).put(context),
    )
    store = ContextStore(log, context_id)
    await store.step(lambda tx: tx.put(*rows))
    return store


async def reopen_context_store(
    path: Path, *, context_id: ContextId = CONTEXT
) -> ContextStore:
    """The store as a Host opens it after a restart."""

    log = await SQLiteMessageLog.open(
        path,
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=LogOwnerId(str(context_id)),
    )
    store = ContextStore(log, context_id)
    store.position = await store.read(lambda rows: rows.position)
    return store
