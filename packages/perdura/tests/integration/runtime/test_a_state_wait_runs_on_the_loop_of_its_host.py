"""A state wait never leaves a test asleep behind a Host on another loop.

The Host's locks and streams wake only waiters of their own loop, so a wait
that held one from the test's loop could miss its release for good.
"""

from __future__ import annotations

import asyncio

import pytest
from helpers.conversation_runs import personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost
from perdura.kernel.context.state import ContextState

pytestmark = pytest.mark.contract_family("runtime.host")


@pytest.mark.asyncio(loop_scope="session")
async def test_a_wait_for_a_worker_lanes_host_runs_on_that_hosts_loop(
    host: LaneHost,
) -> None:
    async def running_loop() -> asyncio.AbstractEventLoop:
        return asyncio.get_running_loop()

    waited_on: list[asyncio.AbstractEventLoop] = []

    def observed(state: ContextState) -> bool:
        waited_on.append(asyncio.get_running_loop())
        return True

    context_id = await personal_context_id(host)
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=observed,
        what="any state",
    )

    host_loop = await host.on_loop(running_loop)
    assert host_loop is not asyncio.get_running_loop()
    assert waited_on == [host_loop]
    assert str(state.record.context_id) == context_id
