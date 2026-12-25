"""A refused Command of a Context says whether its rows or its own form refused it.

Callers that race another writer catch `ContextCommandRefused` alone. A Command
that is malformed is no race, so it does not arrive as that type.
"""

from collections.abc import Callable
from pathlib import Path

import pytest
from helpers.context_store import open_context_store
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.messaging.command_refusal import CommandDecisionRefused
from perdura.kernel.messaging.row_commands import row_command
from perdura.primitive.identities import CommandName
from pydantic import BaseModel, ConfigDict, Field

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.storage")]

_NAME = CommandName("test.refused")


class _Input(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    size: int = 0


class _Another(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _Fact(BaseModel):
    size: int = Field(gt=0)


def _changed_state(_tx: ContextTransaction, _data: _Input) -> None:
    raise ValueError("The row was changed")


def _missing_row(_tx: ContextTransaction, _data: _Input) -> None:
    raise LookupError("The row is gone")


def _changes_nothing(_tx: ContextTransaction, _data: _Input) -> None:
    return


def _invalid_fact(_tx: ContextTransaction, data: _Input) -> None:
    _Fact(size=data.size)


@pytest.mark.parametrize(
    ("write", "data", "refusal", "sentence"),
    [
        (_changed_state, _Input(), ContextCommandRefused, "^The row was changed$"),
        (_missing_row, _Input(), ContextCommandRefused, "^The row is gone$"),
        (_changes_nothing, _Input(), ContextCommandRefused, "changes nothing"),
        (_invalid_fact, _Input(), CommandDecisionRefused, "greater than 0"),
        (_changes_nothing, _Another(), CommandDecisionRefused, "exact model type"),
    ],
)
async def test_the_type_of_a_refusal_tells_a_race_from_a_malformed_command(
    tmp_path: Path,
    write: Callable[[ContextTransaction, _Input], None],
    data: BaseModel,
    refusal: type[Exception],
    sentence: str,
) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    try:
        held = await store.everything()
        with pytest.raises(refusal, match=sentence):
            await store.run(
                {_NAME: row_command(_Input, write)}, _NAME, data, command_id="refused"
            )
        assert await store.everything() == held
    finally:
        await store.log.close()
