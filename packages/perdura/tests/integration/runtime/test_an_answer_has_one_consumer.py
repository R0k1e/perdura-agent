"""An answer its code took starts no model call; an answer nobody took starts one.

A real Host runs the code against a scripted model that counts its requests.
The person answers through the request the Dashboard sends.
"""

import json
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.holding_inference import HELD_TURN, HoldingInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import code_tool_turn, configure_local_provider
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.plugin.channel import InteractionRequestLifecycleState
from perdura.infra.runtime.execution.run_interaction_operations import (
    RunInteractionOperations,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunOutcome,
    CodeRunSettlement,
    InferencePhase,
)
from perdura.kernel.context.conversation import ContextConversationInput
from perdura.kernel.context.state import ContextState
from perdura.kernel.inbox.inputs import conversation_input, inbox_id
from perdura.kernel.legacy.runs import open_runs
from perdura.primitive.identities import ContextId, MessageId, OperationId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_CARD = (
    "card = me.dashboard.request_choice('Pick', 'Pick one.', question='Which?', "
    "options=[{'value': 'blue-option', 'label': 'Blue'}, "
    "{'value': 'red-option', 'label': 'Red'}])\n"
)
_ASK_AND_WAIT = _CARD + "(await card)['value']"
# The wait for the card starts only once the person has answered the question,
# so the test decides that the card's answer comes first.
_ASK_AND_WAIT_LATER = (
    _CARD
    + "item = await work.create('Pick an option', done_when='It is picked.')\n"
    + "question = await me.dashboard.send('Ready?')\n"
    + "await question.response()\n"
    + "picked = (await card)['value']\n"
    # An item left open would have the Runtime remind the idle Agent of it.
    + "await item.cancel(note='Picked.')\n"
    + "picked"
)
_ASK_AND_LEAVE = _CARD + "await me.dashboard.send('Ready?')"


def _cards(state: ContextState) -> list[str]:
    return [
        str(message.message_id)
        for message in state.communication.all_messages()
        if isinstance(message.content, InteractionRequestContent)
    ]


def _question(state: ContextState) -> str | None:
    return next(
        (
            str(message.message_id)
            for message in state.communication.all_messages()
            if getattr(message.content, "text", None) == "Ready?"
        ),
        None,
    )


def _awaited_cards(state: ContextState) -> int:
    return sum(
        operation.request.name == InteractionOperation.GET.value
        for operation in state.unsettled_operations()
    )


def _quiet(state: ContextState) -> bool:
    """Nothing runs and every input has the consumer it will ever have."""

    return (
        not state.code_runs.pending
        and state.code_runs.active_inference() is None
        and all(not item.unowned for item in state.conversation_inputs)
        and not any(
            (frame := state.inbox.frame(delivery.message_id)).meta.name
            == CODE_RUN_SETTLED
            and CodeRunSettlement.model_validate(frame.payload).wakes
            for _, delivery in state.inbox.unread_first_deliveries()
        )
    )


def _answer_input(state: ContextState, answer: str) -> ContextConversationInput:
    item = conversation_input(state, MessageId(answer))
    assert item is not None
    return item


def _read_by_its_own_inference(state: ContextState, answer: str) -> bool:
    """Whether an Inference the answer started read it, and ended."""

    claim = _answer_input(state, answer).claimed_by
    if claim is None or claim.kind is not InputClaimKind.INFERENCE:
        return False
    reader = state.code_runs.inference_admission(OperationId(claim.consumer_id))
    return (
        reader is not None
        and reader.lifecycle is not None
        and reader.lifecycle.phase is InferencePhase.SUCCEEDED
        and answer
        in {
            str(inbox_id(state, reader.origin.input_message_id)),
            *map(str, reader.additional_input_ids),
        }
    )


def _claimed_by_code(state: ContextState, answer: str) -> bool:
    claim = _answer_input(state, answer).claimed_by
    return claim is not None and claim.kind is InputClaimKind.CODE


async def _until(host: LaneHost, context: str, predicate, what: str) -> ContextState:
    return await wait_for_context_state(
        host_server_state(host.app), context_id=context, predicate=predicate, what=what
    )


async def _choose(host: LaneHost, context: str, card: str, value: str) -> str:
    key = f"choose-{value}"
    replied = await host.http.post(
        f"/ui-api/v1/contexts/{context}/channels/messages/respond",
        json={
            "channel_id": str(operator_channel_id(ContextId(context))),
            "reply_to_message_id": card,
            "response": {"intent": "choose_one", "selected_value": value},
        },
        headers=headers(key, key),
    )
    assert replied.status_code == 200, replied.text
    return str(replied.json()["message_id"])


async def _say_ready(host: LaneHost, context: str, question: str | None) -> None:
    channel = operator_channel_id(ContextId(context))
    posted = await host.http.post(
        f"/api/v1/contexts/{context}/channels/{channel}/messages",
        json={"message": "go", "reply_to_message_id": question},
        headers=headers("ready", "ready"),
    )
    assert posted.status_code == 200, posted.text


async def _held(inference: HoldingInference) -> None:
    assert await anyio.to_thread.run_sync(
        inference.holding.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
    )


@pytest.mark.parametrize(
    ("in_flight", "waits_first"),
    [(True, True), (True, False), (False, True)],
    ids=["in-flight", "in-flight-before-the-wait", "idle"],
)
async def test_an_answer_taken_by_code_starts_no_model_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_flight: bool, waits_first: bool
) -> None:
    with HoldingInference(
        code_tool_turn(
            "Ask.",
            _ASK_AND_WAIT if waits_first else _ASK_AND_WAIT_LATER,
            background=True,
        ),
        HELD_TURN,
        *(["Noted."] * 6),
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            if not in_flight:
                inference.release.set()
            await post_directed_message(host, context, "Ask me to pick")
            await _held(inference)
            asked = await _until(
                host,
                context,
                lambda state: bool(_cards(state))
                and (
                    _awaited_cards(state) == 1
                    if waits_first
                    else _question(state) is not None
                )
                and (in_flight or not open_runs(state)),
                "the code to ask and wait",
            )
            (card,) = _cards(asked)
            answer = await _choose(host, context, card, "red-option")
            if not waits_first:
                await _say_ready(host, context, _question(asked))
            settled = await _until(
                host,
                context,
                lambda state: bool(state.code_runs.settled),
                "the code to receive the answer",
            )
            (run,) = settled.code_runs.settled
            assert run.outcome is CodeRunOutcome.SUCCEEDED, run.traceback
            assert run.value_excerpt == "'red-option'"
            assert _claimed_by_code(settled, answer)
            inference.release.set()
            quiet = await _until(host, context, _quiet, "the Agent to go idle")
            assert _claimed_by_code(quiet, answer)
        # The request that ran the code, the one after it, and the one that
        # reads the code's result.
        assert inference.request_count == 3


async def test_two_waiting_codes_each_take_their_own_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ask = code_tool_turn("Ask.", _ASK_AND_WAIT, background=True)
    with HoldingInference(
        ask, "First asked.", ask, HELD_TURN, *(["Noted."] * 6)
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Ask the first")
            await _until(
                host,
                context,
                lambda state: _awaited_cards(state) == 1 and not open_runs(state),
                "the first code to wait",
            )
            await post_directed_message(host, context, "Ask the second")
            await _held(inference)
            waiting = await _until(
                host,
                context,
                lambda state: _awaited_cards(state) == 2,
                "both codes to wait",
            )
            first, second = _cards(waiting)
            order = {
                submission.code_run_id: index
                for index, submission in enumerate(waiting.code_runs.pending)
            }
            answers = [
                await _choose(host, context, second, "red-option"),
                await _choose(host, context, first, "blue-option"),
            ]
            inference.release.set()
            quiet = await _until(host, context, _quiet, "both codes to end")
            values = {
                order[run.claim.code_run_id]: run.value_excerpt
                for run in quiet.code_runs.settled
            }
            assert values == {0: "'blue-option'", 1: "'red-option'"}
            assert all(_claimed_by_code(quiet, answer) for answer in answers)
            consumers = {
                claim.consumer_id
                for answer in answers
                if (claim := _answer_input(quiet, answer).claimed_by) is not None
            }
            assert len(consumers) == 2
        # Two requests for each of the person's messages, one for each result.
        assert inference.request_count == 6


async def test_an_answer_lost_with_its_code_is_read_with_the_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with HoldingInference(
        code_tool_turn("Ask.", _ASK_AND_WAIT, background=True),
        "Asked.",
        *(["Noted."] * 6),
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        with monkeypatch.context() as stopped_before_delivery:
            # The Host stops after the answer is stored and before the waiting
            # code returns it.
            stopped_before_delivery.setattr(
                RunInteractionOperations,
                "lifecycle",
                lambda *_: {
                    "state": InteractionRequestLifecycleState.AWAITING_RESPONSE
                },
            )
            async with open_lane_host(tmp_path) as host:
                context = await personal_context_id(host)
                await post_directed_message(host, context, "Ask me to pick")
                asked = await _until(
                    host,
                    context,
                    lambda state: _awaited_cards(state) == 1 and not open_runs(state),
                    "the code to wait alone",
                )
                (card,) = _cards(asked)
                answer = await _choose(host, context, card, "red-option")
                stored = await _until(
                    host,
                    context,
                    lambda state: conversation_input(state, MessageId(answer))
                    is not None,
                    "the answer to be stored",
                )
                assert _claimed_by_code(stored, answer)
                assert not stored.code_runs.settled
        assert inference.request_count == 2
        async with open_lane_host(tmp_path) as host:
            assert await personal_context_id(host) == context
            quiet = await _until(
                host,
                context,
                lambda state: bool(state.code_runs.settled) and _quiet(state),
                "the interruption and the answer to be read",
            )
            (run,) = quiet.code_runs.settled
            assert run.outcome is CodeRunOutcome.INTERRUPTED
            assert _read_by_its_own_inference(quiet, answer)
        assert inference.request_count == 3
        assert "red-option" in json.dumps(inference.received_payloads[-1])

        async with open_lane_host(tmp_path) as host:
            assert await personal_context_id(host) == context
            assert _quiet(await _until(host, context, _quiet, "the Agent to stay idle"))
        assert inference.request_count == 3


@pytest.mark.parametrize("in_flight", [True, False], ids=["in-flight", "idle"])
async def test_an_answer_no_code_takes_wakes_the_model_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_flight: bool
) -> None:
    with HoldingInference(
        code_tool_turn("Ask.", _ASK_AND_LEAVE),
        HELD_TURN,
        *(["Noted."] * 6),
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            if not in_flight:
                inference.release.set()
            await post_directed_message(host, context, "Ask me to pick")
            await _held(inference)
            asked = await _until(
                host,
                context,
                lambda state: _question(state) is not None
                and not state.code_runs.pending
                and (in_flight or not open_runs(state)),
                "the code to ask and end",
            )
            (card,) = _cards(asked)
            answer = await _choose(host, context, card, "red-option")
            inference.release.set()
            quiet = await _until(
                host,
                context,
                lambda state: conversation_input(state, MessageId(answer)) is not None
                and _quiet(state),
                "the answer to be read",
            )
            assert _read_by_its_own_inference(quiet, answer)
        assert inference.request_count == 3


__all__: list[str] = []
