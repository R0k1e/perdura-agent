"""A card a CodeRun asks: calling submits it, awaiting it returns the answer."""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.execution.syscall import OperationPhase
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ChooseOneResponse,
    IdempotencyKey,
    InteractionIntent,
    InteractionReply,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.execution")

_ASK_AND_AWAIT = (
    "item = await work.create('Pick a color', done_when='The color is chosen.')\n"
    "card = me.dashboard.request_choice('Choose color', 'Pick one color.', "
    "question='Red or blue?', options=[{'value': 'blue', 'label': 'Blue'}, "
    "{'value': 'red', 'label': 'Red'}])\n"
    "await item.update(waiting_for=card)\n"
    "(await card)['value']"
)


def _cards(state: ContextState) -> tuple[str, ...]:
    return tuple(
        str(message.message_id)
        for message in state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
    )


def _awaiting_card(state: ContextState) -> bool:
    return any(
        operation.request.name == InteractionOperation.GET.value
        and operation.phase is OperationPhase.EXECUTING
        for operation in state.operations.operations
    )


@pytest.mark.anyio
async def test_code_awaits_the_card_it_asked_and_the_work_item_wait_clears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Ask which color and wait for the choice.",
                _ASK_AND_AWAIT,
                background=True,
            ),
            "I asked which color.",
            "The color was chosen.",
            # The Runtime reminds the idle Agent of the item it left open.
            "It stays open.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            server = host_server_state(host.app)
            await post_directed_message(host, context, "Pick a color with me")
            waiting = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: bool(state.code_runs.settled)
                or (
                    any(item.waiting_for is not None for item in state.work.items)
                    and _awaiting_card(state)
                ),
                what="the CodeRun to await the card its WorkItem waits for",
            )
            assert not waiting.code_runs.settled, [
                (run.outcome, run.detail, run.traceback)
                for run in waiting.code_runs.settled
            ]
            (card,) = _cards(waiting)
            (item,) = (
                item for item in waiting.work.items if item.waiting_for is not None
            )
            assert item.waiting_for is not None
            assert item.waiting_for.target_id == card
            replied = await host.sdk.interactions.respond(
                SdkContextId(context),
                InteractionReply(
                    channel_id=str(operator_channel_id(ContextId(context))),
                    reply_to_message_id=card,
                    response=ChooseOneResponse(
                        intent=InteractionIntent.CHOOSE_ONE, selected_value="red"
                    ),
                ),
                idempotency_key=IdempotencyKey("code-run-card-choice"),
            )
            assert isinstance(replied, Success), replied
            settled = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: bool(state.code_runs.settled),
                what="the answer to resume the CodeRun awaiting the card",
            )
            (run,) = settled.code_runs.settled
            assert run.outcome is CodeRunOutcome.SUCCEEDED, run.traceback
            assert run.value_excerpt == "'red'"
            assert settled.work.get(item.work_item_id).waiting_for is None


@pytest.mark.anyio
async def test_a_channel_without_a_person_refuses_a_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Ask on a channel Handle that names no person.",
                "dashboard = me.dashboard\n"
                "plain = type(dashboard)(channel_id=dashboard.channel_id, "
                "owner_context_id=dashboard.owner_context_id)\n"
                "try:\n"
                "    await plain.request_choice('Choose', 'Pick one.', "
                "question='Which?', options=[{'value': 'a', 'label': 'A'}])\n"
                "    refusal = None\n"
                "except PermissionError as error:\n"
                "    refusal = str(error)\n"
                "resolved = me.get(dashboard.channel_id)\n"
                "(type(plain).__name__, dashboard.person_present, "
                "'person_present' in (refusal or ''), resolved.person_present)",
            ),
            "The plain channel refused the card.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            server = host_server_state(host.app)
            await post_directed_message(host, context, "Try a card")
            settled = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: bool(state.code_runs.settled),
                what="the CodeRun asking on a channel without a person to settle",
            )
            (run,) = settled.code_runs.settled
            assert run.outcome is CodeRunOutcome.SUCCEEDED, run.traceback
            assert run.value_excerpt == "('ChannelHandle', True, True, True)"
            assert _cards(settled) == ()
