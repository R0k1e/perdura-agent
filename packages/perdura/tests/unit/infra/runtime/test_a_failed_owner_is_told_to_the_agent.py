"""An Agent is told that a Context cannot serve, though its rows still answer."""

from types import SimpleNamespace

import pytest
from helpers.held_contexts import HeldContexts
from helpers.instance_rows import instance_rows
from helpers.plugin_removal import context_directory, held_context
from perdura.abi.context import ContextLifecycle
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.coderun.code_residency import workspace_readings
from perdura.infra.runtime.execution.recorded_runtime_factory import (
    recorded_handle_authorities,
)
from perdura.kernel.execution.handle_authorities import CONTEXT_HANDLE_TYPE
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio
PERSONAL, WORKS, FAILED, CLOSED = (
    ContextId(name) for name in ("personal", "works", "failed", "closed")
)


class _Contexts(HeldContexts):
    """Three Workspaces; the owners of `FAILED` and `CLOSED` cannot serve."""

    def __init__(self) -> None:
        super().__init__(
            (
                held_context(PERSONAL),
                *(
                    held_context(name, parent_context_id=PERSONAL)
                    for name in (WORKS, FAILED)
                ),
                held_context(
                    CLOSED,
                    parent_context_id=PERSONAL,
                    lifecycle=ContextLifecycle.CLOSED,
                ),
            )
        )

    def require_available(self, context_id: ContextId) -> None:
        if context_id in (FAILED, CLOSED):
            raise ContextRuntimeUnavailableError(context_id)


async def test_the_open_workspaces_are_listed_with_the_one_that_failed() -> None:
    directory = context_directory((PERSONAL, WORKS, FAILED, CLOSED))
    runtime = SimpleNamespace(
        contexts=_Contexts(),
        catalog=SimpleNamespace(state=instance_rows(contexts=directory)),
    )

    listed = await workspace_readings(runtime, PERSONAL)

    assert {item.context_id: item.unavailable_reason is None for item in listed} == {
        WORKS: True,
        FAILED: False,
    }


async def test_a_handle_says_whether_its_agent_can_serve() -> None:
    authority = recorded_handle_authorities(_Contexts(), PERSONAL)[CONTEXT_HANDLE_TYPE]

    works = await authority.observe({"context_id": WORKS})
    failed = await authority.observe({"context_id": FAILED})

    assert works is not None
    assert works.data["lifecycle"] == "open"
    assert failed is not None
    assert failed.data["availability"] == "unavailable"
