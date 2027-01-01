"""An Agent that asked v0.1.4 to be woken at a time is woken after the upgrade.

The lived Instance holds both ways it could ask: a workspace whose Agent
suspended itself for five days, and one whose Agent waits ten days on a
WorkItem. A second store holds the same waits of two paused workspaces, whose
times passed before the Agents could take a turn. In a third, v0.1.4 ran its own
Maintenance while the Agents were suspended, after which it woke none of them.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import converse
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers
from helpers.lived_instance import LivedInstance, PackedInstance
from helpers.queued_inference import (
    ProviderRequest,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    input_text,
)
from perdura.abi.plugin.events import TimerAtSource
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.events.occurrences import EventOccurrence
from perdura.kernel.context.events.projections import occurrences
from perdura.primitive.identities import ContextId, OccurredAt

pytestmark = pytest.mark.anyio

_SUSPEND_OVER = "you suspended yourself for 432000 seconds, and that time is over."
_WAIT_OVER = "for waiting on the WorkItem"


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
    """Whether the only timer of this name fired and its function has ended."""

    def ended(state: ContextView) -> bool:
        (record,) = _waits(state, name)
        firings = state.ask(
            lambda rows: occurrences(
                rows, subscription_id=record.subscription.subscription_id
            )
        )
        # The firing is stored before its function starts, and nothing works then.
        return (
            record.fire_count == 1
            and all(
                isinstance(firing, EventOccurrence)
                and state.code_run_end(firing.code_run_id) is not None
                for firing in firings
            )
            and parked(state)
        )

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


async def test_a_wait_for_an_answer_ends_with_the_answer(
    lived: LivedInstance, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person sees that the work needs them, and the answer ends its wait."""

    watching = lived.ids["watch_id"]
    with DelegatedWorkInference(*["Seen."] * 30, tasks={}) as inference:
        await configure_local_provider(lived.root, inference.port, monkeypatch)
        async with lived.opened() as host:

            async def receipt() -> dict[str, object]:
                page = await host.http.get(
                    f"/ui-api/v1/contexts/{watching}/receipts?include_open=true"
                )
                (item,) = (
                    item
                    for item in page.json()["items"]
                    if item["goal"] == "Wait for the answer"
                )
                return item

            waiting = await receipt()
            (asked,) = json.loads(json.dumps(waiting["pending_requests"]))
            answer = await host.http.post(
                f"/ui-api/v1/contexts/{watching}/channels/messages/respond",
                json={
                    "channel_id": asked["channel_id"],
                    "reply_to_message_id": asked["message_id"],
                    "response": {"intent": "confirmation", "confirmed": True},
                },
                headers=headers("ship", "ship"),
            )
            assert answer.status_code == 200, answer.text
            state = await view_context(
                host_server_state(host.app).services.runtime, ContextId(watching)
            )
            answered = await receipt()
    assert waiting["outcome"] == "needs_you"
    assert answered["pending_requests"] == []
    assert [item.waiting_for for item in state.work_items if item.waiting_for] == []


@pytest.fixture
async def paused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PackedInstance:
    return PackedInstance("released_paused_and_forbidden_1", tmp_path, monkeypatch)


async def _resume(host: LaneHost, context_id: str) -> None:
    runtime = host_server_state(host.app).services.runtime
    held = await view_context(runtime, ContextId(context_id))
    answer = await host.http.post(
        f"/ui-api/v1/contexts/{context_id}:resume",
        json={"expected_revision": held.record.control_revision},
        headers=headers(f"resume-{context_id[:6]}", f"resume-{context_id[:6]}"),
    )
    assert answer.status_code == 200, answer.text


@pytest.mark.parametrize(
    ("name", "sentences"),
    [
        (
            "asleep_id",
            ("you suspended yourself for 30 seconds, and that time is over.",),
        ),
        (
            "watch_id",
            (
                f'{_WAIT_OVER} "Wait for the parcel"',
                f'{_WAIT_OVER} "Wait for the answer"',
            ),
        ),
    ],
    ids=["suspend", "work-items"],
)
async def test_a_time_that_passed_while_paused_wakes_once_after_the_resume(
    paused: PackedInstance,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    sentences: tuple[str, ...],
) -> None:
    context_id = ContextId(paused.ids[name])
    with DelegatedWorkInference(*["Seen."] * 30, tasks={}) as inference:
        await configure_local_provider(paused.root, inference.port, monkeypatch)
        async with paused.opened() as host:
            server = host_server_state(host.app)
            held = await view_context(server.services.runtime, context_id)
            await _resume(host, paused.ids[name])
            woken = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: parked(state)
                and len(state.inferences) > len(held.inferences)
                and all(_told(state, sentence) for sentence in sentences),
                what="the Agent to hear that its time passed",
            )
        async with paused.opened() as host:
            server = host_server_state(host.app)
            again = await wait_for_context_state(
                server, context_id=context_id, predicate=parked, what="a quiet start"
            )
    assert [_told(woken, sentence) for sentence in sentences] == [1] * len(sentences)
    assert [_told(again, sentence) for sentence in sentences] == [1] * len(sentences)


async def test_a_time_the_agent_has_read_wakes_nobody_again(
    paused: PackedInstance,
) -> None:
    async with paused.opened() as host:
        woken = await view_context(
            host_server_state(host.app).services.runtime,
            ContextId(paused.ids["woken_id"]),
        )
    assert _waits(woken, "End of a timed suspend") == []


@pytest.fixture
async def maintained(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PackedInstance:
    return PackedInstance("released_suspended_then_maintained_1", tmp_path, monkeypatch)


@pytest.mark.parametrize(
    ("name", "ahead", "words"),
    [
        (
            "asleep_id",
            6 * 86400,
            ("432000 seconds", "I look at the weather again in five days."),
        ),
        ("missed_id", 0, ("45 seconds", "I ask for the answer again in a minute.")),
    ],
    ids=["still-to-come", "passed-in-the-release"],
)
async def test_a_maintenance_of_the_release_does_not_end_a_suspend(
    maintained: PackedInstance,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    ahead: int,
    words: tuple[str, ...],
) -> None:
    """The time comes once, and says what was waited for and since when."""

    context_id = ContextId(maintained.ids[name])
    maintained.clock.move_to(OccurredAt(maintained.clock.now + ahead))
    with DelegatedWorkInference(*["Seen."] * 30, tasks={}) as inference:
        await configure_local_provider(maintained.root, inference.port, monkeypatch)
        for _start in range(2):
            async with maintained.opened() as host:
                state = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context_id,
                    predicate=lambda view: _fired("End of a timed suspend")(view)
                    and _told(view, "suspended yourself") > 0,
                    what="the suspend to end",
                )
            (reason,) = [
                end.decision.reason
                for end in state.code_run_ends
                if end.decision is not None
            ]
            assert all(word in reason for word in words)
            assert reason.startswith("On 2026-12-26T")


async def test_a_turn_the_agent_took_itself_ends_its_suspend(
    maintained: PackedInstance,
) -> None:
    maintained.clock.move_to(OccurredAt(maintained.clock.now + 6 * 86400))
    async with maintained.opened() as host:
        busy = await view_context(
            host_server_state(host.app).services.runtime,
            ContextId(maintained.ids["busy_id"]),
        )
    assert _waits(busy, "End of a timed suspend") == []
