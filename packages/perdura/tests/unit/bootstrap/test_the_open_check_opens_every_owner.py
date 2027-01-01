"""The check of a new version opens the owner of every Context, not only its rows."""

from pathlib import Path

import pytest
from helpers.held_contexts import HeldContexts
from helpers.instance_rows import instance_rows
from helpers.plugin_removal import context_directory, held_context
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.bootstrap.instance_open_check import open_every_context
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio
ROOT, CHILD = ContextId("root"), ContextId("child")


class _Host(HeldContexts):
    """A Host whose `CHILD` can be read, but whose owner does not start."""

    def __init__(self) -> None:
        super().__init__(
            (held_context(ROOT), held_context(CHILD, parent_context_id=ROOT))
        )
        self.state = instance_rows(contexts=context_directory((ROOT, CHILD)))

    async def require_owner(self, context_id: ContextId) -> None:
        if context_id == CHILD:
            raise ContextRuntimeUnavailableError(context_id) from ValueError("no pins")


async def test_a_context_that_answers_but_does_not_open_is_refused(
    tmp_path: Path,
) -> None:
    host = _Host()
    assert (await host.now(CHILD)).record.context_id == CHILD

    report = await open_every_context(host, tmp_path)

    assert report.opened == (ROOT,)
    assert [(item.context_id, item.reason) for item in report.refused] == [
        (CHILD, "ValueError: no pins")
    ]
    assert report.already_unreadable == ()
