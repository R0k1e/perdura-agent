"""The shared fixture: Commands leave the rows of a conversation with code."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT
from helpers.lived_context import open_lived_context
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_RECORD,
    INFERENCE,
    INPUT,
    MESSAGE,
    OPERATION,
    TURN,
)
from perdura.kernel.context.section_rows import read_sections
from perdura.kernel.inbox.claims import calling_code
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]


async def test_a_message_is_answered_with_code(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    inference = await context.answers(await context.hears("Count the files."))
    claim = await context.runs("counting", inference, code="len(files)")
    call = await context.calls(claim, "files.list", {})
    assert await context.read(CONTEXT, lambda rows: len(rows.all(CODE_RUN))) == 1
    assert await context.store.read(lambda rows: calling_code(rows, call) == claim)
    await context.ends(claim, value_excerpt="3")
    await context.concludes(inference, "Three.", turn=1)

    held = await context.store.everything()
    assert [row.text for row in (await context.store.read(read_sections)).tail]
    assert {
        kind.name: len(held.get(kind.name, ()))
        for kind in (MESSAGE, INFERENCE, TURN, CODE_RUN, CODE_RUN_RECORD, OPERATION)
    } == {
        "message": 1,
        "inference": 1,
        "turn": 2,
        "code_run": 0,
        "code_run_record": 1,
        "operation": 1,
    }
    assert all(
        row.ended for row in await context.store.read(lambda rows: rows.all(INPUT))
    )
    await context.close()


async def test_a_child_talks_with_its_parent(tmp_path: Path) -> None:
    parent = ContextId("above")
    context = await open_lived_context(
        tmp_path / "domain.db", context_id=ContextId("below"), parent=parent
    )
    now = await context.snapshot(ContextId("below"))
    assert now.record.parent_context_id == parent
    with pytest.raises(KeyError):
        await context.snapshot(CONTEXT)
    await context.close()
