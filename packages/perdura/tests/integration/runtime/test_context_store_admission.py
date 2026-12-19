"""Native Context roots enter through the existing SQLite artifact boundary."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.current_state import (
    assemble_context_state,
    plan_initial_context_state,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.message_log import LegacyRuntimeStateDetected
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.contract_family("runtime.storage")


def _definitions() -> EffectiveMessageDefinitionRegistry:
    registry = MessageDefinitionRegistry()
    registry.close()
    definitions, _installer = compose_effective_message_definition_registry(registry)
    return definitions


def _state() -> ContextState:
    context_id = ContextId("research")
    return ContextState(
        record=ContextRecord(
            context_id=context_id,
            parent_context_id=ContextId("root"),
            layer=AgentRole.WORKSPACE,
            title="Research",
            instructions="A child retains its own identity",
        ),
    )


@pytest.mark.anyio
async def test_native_context_store_reopens_the_supplied_state_without_replay(
    tmp_path: Path,
) -> None:
    state = _state()
    path = tmp_path / "domain.db"
    created = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(state.record.context_id)),
        initial_plan=plan_initial_context_state(state),
    )
    assert assemble_context_state(await created.read_complete_state()) == state
    await created.close()
    reopened = await SQLiteMessageLog.open(
        path,
        definitions=_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(state.record.context_id)),
    )
    try:
        assert assemble_context_state(await reopened.read_complete_state()) == state
    finally:
        await reopened.close()


@pytest.mark.anyio
async def test_context_creation_requires_a_provisioned_plan_before_touching_disk(
    tmp_path: Path,
) -> None:
    before = tuple(tmp_path.iterdir())
    with pytest.raises(ValueError, match=r"initial.*plan"):
        await SQLiteMessageLog.create_exclusive(
            tmp_path / "domain.db",
            definitions=_definitions(),
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("research"),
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
            owner_id=ActorStateOwnerId("research"),
        )
    assert path.read_bytes() == before
