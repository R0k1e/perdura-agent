"""A Context owner commits a post into a long history without reading it."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.aging_context import open_aging_context, recover_aging_context
from helpers.long_history import agent_post, maintained_history
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.context.actor import HELD_GROWTH_BEFORE_RESELECTION
from perdura.kernel.context.state import CurrentContextState
from perdura.kernel.messaging.command_refusal import CommandRefusal
from perdura.primitive.identities import MessageId

pytestmark = pytest.mark.contract_family("runtime.storage")

HISTORY = 10_000


@pytest.mark.anyio
async def test_posts_into_a_long_history_read_only_their_own_identities(
    tmp_path: Path,
) -> None:
    async with open_aging_context(tmp_path, initial_state=maintained_history(HISTORY)):
        pass
    # Past the growth after which the owner selects its held view again.
    posted = tuple(
        MessageId(f"posted-{index}")
        for index in range(HELD_GROWTH_BEFORE_RESELECTION + 20)
    )
    reads: list[MessageId] = []
    async with open_aging_context(
        tmp_path, reopen=True, message_reads=reads
    ) as context:
        held_at_open = len(context.state.communication.messages)
        for index, message_id in enumerate(posted):
            await context.ask(
                f"post-{index}", POST_MESSAGE, agent_post(message_id, index)
            )
            communication = context.state.communication
            # The owner decides on its held Messages: the commit read only
            # the identity it posted, to know it is new.
            assert reads == list(posted[: index + 1])
            assert not communication.is_complete
            assert communication.message_count == HISTORY + index + 1
            # It holds what it opened with and what it posted, never the
            # history; the Context's tail keeps the posted Messages held.
            assert len(communication.messages) <= held_at_open + index + 1
        # An identity the history already has is refused, and the owner goes on.
        with pytest.raises(CommandRefusal):
            await context.ask(
                "post-again",
                POST_MESSAGE,
                agent_post(MessageId("earlier-3"), len(posted)),
            )
        await context.ask(
            "post-last", POST_MESSAGE, agent_post(MessageId("last"), len(posted) + 1)
        )
        installed = context.state
        definitions = context.definitions

    recovered = await recover_aging_context(tmp_path, definitions)
    messages = recovered.communication.all_messages()
    assert len(messages) == HISTORY + len(posted) + 1
    assert tuple(message.message_id for message in messages[HISTORY:]) == (
        *posted,
        MessageId("last"),
    )
    assert messages[:HISTORY] == maintained_history(HISTORY).communication.messages
    # The held commits wrote the records the whole history rebuilds: the view
    # a restart selects from the store is the one the history selects.
    async with open_aging_context(tmp_path, reopen=True) as reopened:
        assert reopened.state == recovered.current_view()
        assert reopened.state.log_position == installed.log_position


@pytest.mark.anyio
@pytest.mark.parametrize("history", [0, 5])
async def test_a_view_that_holds_every_message_is_not_the_complete_state(
    tmp_path: Path, history: int
) -> None:
    async with open_aging_context(tmp_path, initial_state=maintained_history(history)):
        pass
    async with open_aging_context(
        tmp_path, reopen=True, history_idle_seconds=0.05
    ) as context:
        await context.ask("post", POST_MESSAGE, agent_post(MessageId("post"), 0))
        # The decision state holds every Message of so short a history; the
        # complete state a reader asks for is the one the store recovers.
        complete = await context.actor.complete_state()
        definitions = context.definitions
        recovered = await recover_aging_context(tmp_path, definitions)
        assert complete == recovered
        await context.ask("again", POST_MESSAGE, agent_post(MessageId("again"), 1))
        # Released after it goes unused, it reads its history back.
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not isinstance(context.actor.state, CurrentContextState):
                await anyio.sleep(0.05)
        reloaded = await context.actor.complete_state()
        assert reloaded == await recover_aging_context(tmp_path, definitions)
