"""A trailing return of a constant after a closeout completes the Context goal.

A last-statement `return` of a constant is taken when a complete or a send
precedes it. A taken return settles the goal once no WorkItem is open: the
closed WorkItems keep their phases and a sent Message stays sent. Which return blocks are taken is
decided on the Step body's tree and is held at that layer by the
canonical-code unit tests; this file keeps the one public Run that takes one.

The test drives the real public Context API against a real instance, a real
scripted inference peer, and a real sandbox subprocess.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.http_app import read_test_context_state, read_test_context_steps
from helpers.queued_inference import execute_python_turn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    scripted_agent_host,
)
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.kernel.context.work.records import WorkPhase
from perdura.primitive.identities import ContextId
from perdura.sdk import ChannelId
from perdura.sdk import (
    ContextId as PublicContextId,
)
from perdura.sdk._generated.models import ChannelTextMessageData
from returns.result import Success

_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()

_CLOSE_ONE_OF_TWO_SEND_THEN_RETURN = execute_python_turn(
    "Opening two WorkItems, completing one, cancelling the other, sending, and returning.",
    '''first = await work.create(
    goal="Close the first item.",
    refs=[me.context],
    done_when=["the first item is closed"],
)
second = await work.create(
    goal="Close the second item.",
    refs=[me.context],
    done_when=["the second item is closed"],
)
await first.start()
await second.start()
await first.complete()
await second.cancel()
await me.dashboard.send("done")
return "done"''',
)


@pytest.mark.anyio
async def test_a_closeout_then_a_return_ends_the_task_and_keeps_context_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_CLOSE_ONE_OF_TWO_SEND_THEN_RETURN,),
    ) as (client, inference):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(
                client,
                "complete one of two, send, then return",
                permissions=_OWNED_CONTEXT_PERMISSIONS,
            )
        assert inference.request_count == 1, "the return was taken in its own Step"

        assert run.output == "done", "the taken return carries its constant"
        steps = await read_test_context_steps(store_root, ContextId(run.context_id))
        assert [step.status for step in steps] == ["completed"], (
            "the one Step that returned completed"
        )

        channels = await client.channels.list_channels(PublicContextId(run.context_id))
        assert isinstance(channels, Success), channels
        default = next(
            channel for channel in channels.unwrap().root if channel.is_default
        )
        messages = await client.channels.list_messages(
            PublicContextId(run.context_id), ChannelId(default.channel_id)
        )
        assert isinstance(messages, Success), messages
        assert [
            message.data.text
            for message in messages.unwrap().messages
            if isinstance(message.data, ChannelTextMessageData)
        ].count("done") == 1, "the Message sent before the return stays sent once"

        state = await read_test_context_state(store_root, ContextId(run.context_id))
        assert [(item.goal, item.phase) for item in state.work.items] == [
            ("Close the first item.", WorkPhase.COMPLETED),
            ("Close the second item.", WorkPhase.CANCELLED),
        ], "the return settles the Run and keeps the closeouts it followed"


pytestmark = pytest.mark.contract_family("runtime.execution")
