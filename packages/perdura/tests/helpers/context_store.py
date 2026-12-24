"""One Context store file on which row Commands run as the owner runs them."""

from collections.abc import Callable
from pathlib import Path

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.current_state import plan_initial_context_state
from perdura.kernel.context.interrupted_request import OpenModelRequest
from perdura.kernel.context.models import ContextMetadata, ContextRecord
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import CONTEXT_KINDS, ContextTransaction
from perdura.kernel.context.settings_commands import (
    CONTEXT_SETTINGS_CHANGED,
    ContextSettingsChanged,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command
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
_STEP = CommandName("test.step")


class _Step(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    number: int


class ContextStore:
    """A Context whose rows a test writes and reads through real commits."""

    def __init__(self, log: SQLiteMessageLog) -> None:
        self.log = log
        self._steps = 0

    async def run(
        self,
        commands: dict[CommandName, RowCommand[ContextTransaction]],
        name: CommandName,
        data: BaseModel,
        *,
        command_id: str,
        open_request: OpenModelRequest | None = None,
    ) -> CommittedCommand[ContextTransaction]:
        return await execute_command(
            self.log,
            commands,
            Command(command_id=CommandId(command_id), name=name, data=data),
            lambda rows, position, _command: ContextTransaction(
                rows, position, open_request=open_request
            ),
        )

    async def step(self, write: Callable[[ContextTransaction], None]) -> None:
        """Commit what `write` does, beside one fact that says nothing of it."""

        self._steps += 1

        def stated(tx: ContextTransaction, data: _Step) -> None:
            write(tx)
            tx.fact(
                MessageId(f"step-{data.number}"),
                CONTEXT_SETTINGS_CHANGED,
                ContextSettingsChanged(
                    context_id=CONTEXT,
                    expected_revision=0,
                    settings=ExecutionSettings(),
                ),
                at=OccurredAt(float(data.number)),
                source=SOURCE,
            )

        await self.run(
            {_STEP: row_command(_Step, stated)},
            _STEP,
            _Step(number=self._steps),
            command_id=f"step-{self._steps}",
        )

    async def read[ValueT](self, question: Callable[[ContextRows], ValueT]) -> ValueT:
        """Put one question to the Context, as its owner does."""

        return await self.log.read_rows(
            lambda rows, position: question(ContextRows(rows, position))
        )

    async def everything(self) -> dict[str, tuple[BaseModel, ...]]:
        """Every row of the store, by the name of its kind."""

        return await self.read(
            lambda rows: {
                kind.name: held for kind in CONTEXT_KINDS if (held := rows.all(kind))
            }
        )


async def open_context_store(path: Path, *rows: BaseModel) -> ContextStore:
    """A new store holding one open Context and these rows."""

    context = ContextMetadata(
        context_id=CONTEXT,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        instructions="",
        opened_message_id=MessageId("opened"),
    )
    log = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(CONTEXT)),
        initial_plan=plan_initial_context_state(
            ContextState(record=ContextRecord.model_validate(context.model_dump()))
        ),
    )
    store = ContextStore(log)
    await store.step(lambda tx: tx.put(context, *rows))
    return store
