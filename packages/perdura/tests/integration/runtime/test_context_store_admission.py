"""Native Context roots enter through the existing SQLite artifact boundary."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.first_rows import write_first_rows
from perdura.kernel.context.models import ContextMetadata, ContextRecord
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import ContextTransaction, context_record
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.kernel.messaging.message_log import LegacyRuntimeStateDetected
from perdura.primitive.identities import ContextId, LogPosition

pytestmark = pytest.mark.contract_family("runtime.storage")


def _definitions() -> EffectiveMessageDefinitionRegistry:
    registry = MessageDefinitionRegistry()
    registry.close()
    definitions = EffectiveMessageDefinitionRegistry(registry)
    return definitions


def _read(rows, position: LogPosition) -> ContextRecord:
    return context_record(ContextRows(rows, position))


def _record() -> ContextRecord:
    return ContextRecord(
        context_id=ContextId("research"),
        parent_context_id=ContextId("root"),
        layer=AgentRole.WORKSPACE,
        title="Research",
        instructions="A child retains its own identity",
    )


@pytest.mark.anyio
async def test_native_context_store_reopens_the_supplied_context_without_replay(
    tmp_path: Path,
) -> None:
    record = _record()
    metadata = ContextMetadata.model_validate(
        record.model_dump(mode="python", exclude={"declarations"})
    )
    path = tmp_path / "domain.db"
    created = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=LogOwnerId(str(record.context_id)),
        first_rows=lambda rows: write_first_rows(
            ContextTransaction(rows, LogPosition(0)), metadata, record.declarations
        ),
    )
    assert await created.read_rows(_read) == record
    await created.close()
    reopened = await SQLiteMessageLog.open(
        path,
        definitions=_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=LogOwnerId(str(record.context_id)),
    )
    try:
        assert await reopened.read_rows(_read) == record
    finally:
        await reopened.close()


@pytest.mark.anyio
async def test_context_creation_requires_a_provisioned_plan_before_touching_disk(
    tmp_path: Path,
) -> None:
    before = tuple(tmp_path.iterdir())
    with pytest.raises(ValueError, match=r"starts with its rows"):
        await SQLiteMessageLog.create_exclusive(
            tmp_path / "domain.db",
            definitions=_definitions(),
            scope=MessageScope.CONTEXT,
            owner_id=LogOwnerId("research"),
        )
    assert tuple(tmp_path.iterdir()) == before


@pytest.mark.anyio
async def test_fixed_scope_format_refuses_without_modifying_the_source(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA application_id = 1348033613")
        connection.execute("PRAGMA user_version = 1")
        connection.commit()
    finally:
        connection.close()
    before = path.read_bytes()
    with pytest.raises(LegacyRuntimeStateDetected):
        await SQLiteMessageLog.open(
            path,
            definitions=_definitions(),
            scope=MessageScope.CONTEXT,
            owner_id=LogOwnerId("research"),
        )
    assert path.read_bytes() == before
