"""Observe a task before its first step and after cancellation on a real Host."""

from pathlib import Path

import pytest
from helpers.http_app import read_test_context_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Person
from helpers.queued_inference import configure_local_provider
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio


async def test_cancelling_before_the_first_step_closes_the_coroutine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(
            "Cancel work",
            """import asyncio, gc
async def fetch_ticket():
    raise RuntimeError("started")
task = asyncio.create_task(fetch_ticket())
print(task.get_coro().cr_code.co_name)
print(repr(task))
print(task.get_coro().__qualname__)
task.cancel()
try:
    await task
except asyncio.CancelledError:
    pass
del task
try:
    async with asyncio.TaskGroup() as group:
        group.create_task(fetch_ticket())
        raise ValueError("stop the group")
except* ValueError:
    pass
await asyncio.sleep(0)
gc.collect()
await me.dashboard.send("Finished")
""",
        )
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Tickets")
            await person.write(agent, "Cancel work")
            await person.told(agent, "Finished")
            await person.rests(agent)
            state = await host.read(read_test_context_state, ContextId(agent))
            [settled] = state.code_run_ends
            assert not settled.stderr_tail, (settled.stderr_tail, settled.stdout_tail)
            name, task_repr, qualname = settled.stdout_tail.splitlines()
            assert name == qualname == "fetch_ticket"
            assert name in task_repr
