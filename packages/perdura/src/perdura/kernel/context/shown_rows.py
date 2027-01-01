"""Keep what code shows the model, as a fact and on the CodeRun that showed it."""

from __future__ import annotations

from perdura.abi.execution.syscall import CodeRunOperationOrigin
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.file_shown import FILE_SHOWN
from perdura.abi.plugin.observation_shown import OBSERVATION_SHOWN
from perdura.kernel.context.code_run_shown import shown_item
from perdura.kernel.context.rows import (
    CODE_RUN_CLAIM,
    CODE_RUN_RECORD,
    OPERATION,
    ContextTransaction,
)
from perdura.kernel.execution.file_shown_messages import (
    SHOW_FILE_SHOWN,
    PublishFileShown,
)
from perdura.kernel.execution.observation_shown_messages import (
    SHOW_OBSERVATION,
    PublishObservationShown,
)
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.primitive.identities import CommandName, RuntimeComponentId


def _source(component: str) -> RuntimeMessageSource:
    return RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId(component),
    )


def publish_file_shown(tx: ContextTransaction, data: PublishFileShown) -> None:
    """Commit a shown file, which its resource holds."""

    tx.fact(
        data.message_id,
        FILE_SHOWN,
        data.fact,
        at=data.occurred_at,
        source=_source("actor:context:file-shown"),
    )
    _keep_on_code_run(tx)


def publish_observation_shown(
    tx: ContextTransaction, data: PublishObservationShown
) -> None:
    """Commit one page of a shown Python value."""

    tx.fact(
        data.message_id,
        OBSERVATION_SHOWN,
        data.fact,
        at=data.occurred_at,
        source=_source("actor:context:observation-shown"),
    )
    _keep_on_code_run(tx)


def _keep_on_code_run(tx: ContextTransaction) -> None:
    """Put the fact appended last on the record of the running code that sent it."""

    item = shown_item(tx.facts[-1])
    if item is None:
        return
    operation = tx.get(OPERATION, str(item.operation_id))
    if operation is None or not isinstance(operation.origin, CodeRunOperationOrigin):
        return
    claim = tx.get(CODE_RUN_CLAIM, str(operation.origin.claim_message_id))
    record = None if claim is None else tx.get(CODE_RUN_RECORD, str(claim.code_run_id))
    if record is not None:
        tx.put(record.model_copy(update={"shown": (*record.shown, item)}))


SHOWN_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    SHOW_FILE_SHOWN: row_command(PublishFileShown, publish_file_shown),
    SHOW_OBSERVATION: row_command(PublishObservationShown, publish_observation_shown),
}


__all__ = ["SHOWN_COMMANDS"]
