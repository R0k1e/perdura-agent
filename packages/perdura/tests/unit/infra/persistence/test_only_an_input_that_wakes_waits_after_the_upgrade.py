"""What a released store holds as answered or the Agent's own is no waiting input."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.histories_on_rows import open_upgraded
from perdura.kernel.inbox.damaged_inputs import sound_inputs

pytestmark = pytest.mark.anyio

_PERSISTED = Path(__file__).parents[3] / "fixtures/persisted"


@pytest.mark.parametrize(
    "store",
    ["released_step_work_1/awaiting_approval", "released_messages_1/approval_answered"],
    ids=("its own card", "an answer its Run read"),
)
async def test_nothing_that_never_wakes_the_agent_waits_after_the_upgrade(
    store: str, tmp_path: Path
) -> None:
    upgraded = await open_upgraded(_PERSISTED / store / "instance", tmp_path / "copy")
    for context_id in upgraded.context_ids():
        waiting = await upgraded.read(
            context_id, lambda rows: sound_inputs(rows, "unclaimed")
        )
        assert waiting == ()
    await upgraded.close()
