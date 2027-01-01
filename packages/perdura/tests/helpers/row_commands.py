"""Run one row Command the three ways every Command must survive."""

import pytest
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.messaging.row_commands import RowCommand
from perdura.primitive.identities import CommandName
from pydantic import BaseModel

from helpers.context_store import ContextStore


async def commit(
    store: ContextStore,
    commands: dict[CommandName, RowCommand[ContextTransaction]],
    name: CommandName,
    data: BaseModel,
    *,
    command_id: str,
) -> tuple[str, ...]:
    """Commit a Command, retry it under its id, and name the facts it stated."""

    first = await store.run(commands, name, data, command_id=command_id)
    assert first.transaction is not None
    held = await store.everything()
    retried = await store.run(commands, name, data, command_id=command_id)
    assert retried.transaction is None
    assert retried.receipt == first.receipt
    assert await store.everything() == held
    return tuple(str(fact.meta.name) for fact in first.transaction.facts)


async def refuse(
    store: ContextStore,
    commands: dict[CommandName, RowCommand[ContextTransaction]],
    name: CommandName,
    data: BaseModel,
    *,
    error: type[Exception],
    match: str,
) -> None:
    """A Command that is refused for this reason and writes nothing."""

    held = await store.everything()
    with pytest.raises(error, match=match):
        await store.run(commands, name, data, command_id=f"refused-{match}")
    assert await store.everything() == held
