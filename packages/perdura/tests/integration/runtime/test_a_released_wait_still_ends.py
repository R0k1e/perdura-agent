"""An Agent that asked v0.1.4 to be woken at a time is woken after the upgrade.

The lived Instance holds both ways it could ask: a workspace whose Agent
suspended itself for five days, and one whose Agent waits ten days on a
WorkItem. It also holds two Agents that were called with something and have
not answered yet.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import converse
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.lived_instance import LivedInstance
from helpers.queued_inference import (
    ProviderRequest,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    input_text,
)
from perdura.abi.plugin.events import TimerAtSource
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.primitive.identities import ContextId, OccurredAt

pytestmark = pytest.mark.anyio

_SUSPEND_OVER = "You suspended yourself for 432000 seconds, and that time is over."
_WAIT_OVER = "The time you set for waiting on the WorkItem"


@pytest.fixture
async def lived(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LivedInstance:
    return LivedInstance(tmp_path, monkeypatch)


def _waits(state: ContextView, name: str) -> list[EventSubscriptionRecord]:
    return [
        record
        for record in state.subscriptions
        if (record.subscription.name or "").startswith(name)
    ]


class _AnswersOneAgent(DelegatedWorkInference):
    """Answers the request that holds a question with its program.

    Several Agents of the store ask their model at the start, so an answer
    queued for one can go to another.
    """

    def __init__(self) -> None:
        super().__init__(tasks={})
        self.asked: dict[str, str] = {}

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        text = input_text(request.payload)
        for question, program in tuple(self.asked.items()):
            if question in text:
                del self.asked[question]
                return execute_python_turn("Answer.", program)
        return super()._answer_outside_the_script(request)


def _due(timer: EventSubscriptionRecord) -> OccurredAt:
    source = timer.subscription.source
    assert isinstance(source, TimerAtSource)
    return OccurredAt(source.fire_at)


def _told(state: ContextView, sentence: str) -> int:
    """How often a timer woke the model with this sentence."""

    return sum(
        settlement.decision is not None and sentence in settlement.decision.reason
        for settlement in state.code_run_ends
    )


def _fired(name: str) -> Callable[[ContextView], bool]:
    """Whether the only timer of this name fired and nothing works any more."""

    def ended(state: ContextView) -> bool:
        (record,) = _waits(state, name)
        return record.fire_count == 1 and parked(state)

    return ended


async def test_a_suspended_agent_wakes_at_its_time(
    lived: LivedInstance, monkeypatch: pytest.MonkeyPatch
) -> None:
    asleep = ContextId(lived.ids["asleep_id"])
    with DelegatedWorkInference(*["Seen."] * 20, tasks={}) as inference:
        await configure_local_provider(lived.root, inference.port, monkeypatch)
        async with lived.opened() as host:
            server = host_server_state(host.app)
            before = await view_context(server.services.runtime, asleep)
            (timer,) = _waits(before, "End of a timed suspend")
            lived.clock.move_to(_due(timer))
            woken = await wait_for_context_state(
                server,
                context_id=asleep,
                predicate=lambda state: _fired("End of a timed suspend")(state)
                and len(state.inferences) > len(before.inferences),
                what="the timed suspend to end",
            )
    assert _told(before, _SUSPEND_OVER) == 0
    assert _told(woken, _SUSPEND_OVER) == 1


async def test_an_agent_woken_earlier_is_not_woken_for_its_suspend(
    lived: LivedInstance, monkeypatch: pytest.MonkeyPatch
) -> None:
    asleep = ContextId(lived.ids["asleep_id"])
    with DelegatedWorkInference(*["Seen."] * 20, tasks={}) as inference:
        await configure_local_provider(lived.root, inference.port, monkeypatch)
        async with lived.opened() as host:
            server = host_server_state(host.app)
            await converse(host, lived.ids["asleep_id"], "How is the weather?")
            answered = await view_context(server.services.runtime, asleep)
            (timer,) = _waits(answered, "End of a timed suspend")
            lived.clock.move_to(_due(timer))
            after = await wait_for_context_state(
                server,
                context_id=asleep,
                predicate=_fired("End of a timed suspend"),
                what="the overtaken suspend to end quietly",
            )
    assert _told(after, _SUSPEND_OVER) == 0
    assert len(after.inferences) == len(answered.inferences)


async def test_a_time_past_before_the_upgrade_wakes_once(
    lived: LivedInstance, monkeypatch: pytest.MonkeyPatch
) -> None:
    asleep = ContextId(lived.ids["asleep_id"])
    lived.clock.move_to(OccurredAt(lived.clock.now + 6 * 86400))
    with DelegatedWorkInference(*["Seen."] * 30, tasks={}) as inference:
        await configure_local_provider(lived.root, inference.port, monkeypatch)
        told = []
        for _start in range(2):
            async with lived.opened() as host:
                state = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=asleep,
                    predicate=lambda view: _fired("End of a timed suspend")(view)
                    and len(view.inferences) == 2,
                    what="the past suspend to end at the start",
                )
            told.append(_told(state, _SUSPEND_OVER))
    assert told == [1, 1]


@pytest.mark.parametrize("ended", [False, True], ids=["open", "ended"])
async def test_a_wait_on_a_work_item_ends_at_its_time(
    lived: LivedInstance, monkeypatch: pytest.MonkeyPatch, ended: bool
) -> None:
    watching = ContextId(lived.ids["watch_id"])
    question = "Is the day over?"
    with _AnswersOneAgent() as inference:
        await configure_local_provider(lived.root, inference.port, monkeypatch)
        async with lived.opened() as host:
            server = host_server_state(host.app)
            before = await view_context(server.services.runtime, watching)
            (item,) = (
                item for item in before.work_items if item.goal == "Wait for a day"
            )
            if ended:
                inference.asked[question] = (
                    f"await me.get({str(item.work_item_id)!r})"
                    ".cancel(note='No longer needed.')\n"
                )
            for _ in range(30):
                inference.enqueue_response("Seen.")
            await converse(host, lived.ids["watch_id"], question)
            (timer,) = _waits(before, "Wait on: Wait for a day")
            lived.clock.move_to(_due(timer))
            after = await wait_for_context_state(
                server,
                context_id=watching,
                predicate=_fired("Wait on: Wait for a day"),
                what="the wait on the WorkItem to end",
            )
    (kept,) = (
        kept for kept in after.work_items if kept.work_item_id == item.work_item_id
    )
    assert (kept.phase.value == "active") is not ended
    assert _told(after, _WAIT_OVER) == (0 if ended else 1)
