"""A large Command retains its fingerprint and its idempotent receipt.

A Command commits JSON containing fractions, large integers,
non-ASCII and non-BMP text. The stored fingerprint matches the frozen fixture
from the existing canonical representation, and a matching retry returns the
same receipt without appending another Message.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import pytest
from perdura.abi.notice.message import (
    ExternalProtocolData,
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import (
    Command,
    CommandFingerprint,
)
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.messaging.row_commands import execute_command, row_command
from perdura.kernel.messaging.rows import KindTable, Transaction
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, JsonValue

pytestmark = pytest.mark.contract_family("runtime.execution")

_RECORD = CommandName("instance.record_result")
_RECORDED = parse_message_name("instance.result_recorded")
_ROWS = 2_000


class _RecordResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    result_id: str
    result: Annotated[JsonValue, ExternalProtocolData(protocol="test.large-result")]


class _ResultRecorded(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    result_id: str


class _Results(Transaction):
    kinds = KindTable()


def _record(tx: _Results, data: _RecordResult) -> None:
    tx.append(
        Message(
            meta=MessageMeta(
                id=MessageId(f"recorded-{data.result_id}"),
                name=_RECORDED,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("actor:backend"),
                ),
                at=OccurredAt(1.0),
            ),
            data=_ResultRecorded(result_id=data.result_id),
        )
    )


_COMMANDS = {_RECORD: row_command(_RecordResult, _record)}


async def _open(path: Path) -> SQLiteMessageLog:
    registry = MessageDefinitionRegistry()
    registry.register(
        MessageDefinition(
            name=_RECORDED,
            scope=MessageScope.INSTANCE,
            payload=_ResultRecorded,
            schema_version=SchemaVersion(1),
            reducer=lambda state, _message: state,
        )
    )
    registry.close()
    definitions, _installer = compose_effective_message_definition_registry(registry)
    return await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )


async def _submit(log: SQLiteMessageLog, command: Command) -> AppendReceipt:
    committed = await execute_command(
        log,
        _COMMANDS,
        command,
        lambda store, position, _command: _Results(store, position),
    )
    return committed.receipt


def _large_result(seed: int) -> JsonValue:
    return {
        "stdout": "total 42 drwxr-xr-x fichier-\u00e9 \U0001f600\n" * _ROWS,
        "rows": [
            {
                "id": row,
                "name": f"row-{row}-{seed}",
                "score": row / 7,
                "checksum": 2**60 + row,
                "ok": row % 2 == 0,
                "note": None,
            }
            for row in range(_ROWS)
        ],
    }


def _command(command_id: str, *, seed: int) -> Command:
    return Command(
        command_id=CommandId(command_id),
        name=_RECORD,
        data=_RecordResult(result_id=command_id, result=_large_result(seed)),
    )


@pytest.mark.anyio
async def test_a_large_result_keeps_its_stored_fingerprint_and_idempotent_receipt(
    tmp_path: Path,
) -> None:
    log = await _open(tmp_path / "instance.db")
    first = _command("result-1", seed=1)
    try:
        committed = await _submit(log, first)
        retried = await _submit(log, _command("result-1", seed=1))
        await _submit(log, _command("result-2", seed=2))
        stored = await log.read_command_receipt(first.command_id)
        assert await log.high_water() == LogPosition(2)
    finally:
        await log.close()

    assert retried == committed
    assert stored is not None
    assert stored.command_fingerprint == CommandFingerprint(
        f"{0xED43FC92B5290FCD31D5673B2164F5F58924224C023DAD71410957E4D1689843:064x}"
    )
