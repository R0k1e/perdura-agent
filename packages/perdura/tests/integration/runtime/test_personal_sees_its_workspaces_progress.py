"""Personal sees what each Workspace is doing and how far its delegation is.

A real Host runs both Agents on the CodeRun path; the model's turns are
scripted. The Workspace reports progress and then waits for a person's choice.
Personal's prompt and `me.context.state` show the same directory row, read
from the Workspace's current state; a hidden row returns once it changes.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import configure_local_provider, execute_python_turn
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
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

pytestmark = pytest.mark.contract_family("runtime.context")

_WAIT_FOR_A_CHOICE = """await item.update(progress="3 of 5 entries read")
card = me.dashboard.request_choice(
    "Choose a book", "Pick one.", question="Which book?",
    options=[{"value": "main", "label": "Main"}, {"value": "side", "label": "Side"}],
)
await item.update(waiting_for=card)
await item.complete(result=(await card)["value"])"""

_READ_AND_HIDE = """rows = [e["text"] for e in me.context.state if e["kind"] == "workspace"]
me.context.state[:] = [e for e in me.context.state if e["kind"] != "workspace"]
rows[0]"""


def _cards(state: ContextState) -> list[str]:
    return [
        str(message.message_id)
        for message in state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
    ]


def _current_state_at(inference: DelegatedWorkInference, marker: str) -> str:
    """The current state of the first request that shows the marker."""

    prompt = next(
        text
        for payload in inference.received_payloads
        if marker in (text := str(payload["messages"]))
    )
    return prompt.rpartition("[Current state]")[2]


@pytest.mark.anyio
async def test_the_directory_row_follows_the_workspace_and_its_delegation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with DelegatedWorkInference(
        execute_python_turn(
            "Open the ledger and have it summed.",
            "ledger = await workspace.open('Keep the ledger')\n"
            "item = await ledger.delegate('sum-' + 'the-ledger')\n"
            "item.work_item_id",
        ),
        *("Noted.",) * 8,
        tasks={"sum-the-ledger": _WAIT_FOR_A_CHOICE},
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "Start my ledger")
            started = await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: bool(state.code_runs.settled),
                what="Personal to delegate the sum",
            )
            (delegation,) = started.delegations
            ledger = str(delegation.receiver_context_id)
            waiting = await wait_for_context_state(
                server,
                context_id=ledger,
                predicate=lambda state: any(
                    item.waiting_for is not None for item in state.work.items
                ),
                what="the ledger to wait for the person's choice",
            )
            row = (
                f'{ledger}  waiting for the user  "Keep the ledger"\n'
                f"  delegated {delegation.work_item_id} "
                f"[{waiting.work.get(delegation.work_item_id).phase.value}] "
                "3 of 5 entries read"
            )

            inference.answer_when(
                "how-is-the-ledger", execute_python_turn("Look.", _READ_AND_HIDE)
            )
            await post_directed_message(host, personal_id, "how-is-the-ledger")
            read = await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: len(state.code_runs.settled) == 2,
                what="Personal's code to read and hide the row",
            )
            assert read.code_runs.settled[-1].value_excerpt == repr(row)
            asked = _current_state_at(inference, "how-is-the-ledger")
            assert f"[workspace:{ledger}]" in asked
            assert "3 of 5 entries read" in asked

            inference.answer_when("thank-you-note", "You are welcome.")
            await post_directed_message(host, personal_id, "thank-you-note")
            await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: any(
                    note.text == "You are welcome." for note in state.code_runs.notes
                ),
                what="Personal to answer with the row hidden",
            )
            assert f"[workspace:{ledger}]" not in _current_state_at(
                inference, "thank-you-note"
            )

            (card,) = _cards(waiting)
            replied = await host.sdk.interactions.respond(
                SdkContextId(ledger),
                InteractionReply(
                    channel_id=str(operator_channel_id(ContextId(ledger))),
                    reply_to_message_id=card,
                    response=ChooseOneResponse(
                        intent=InteractionIntent.CHOOSE_ONE, selected_value="main"
                    ),
                ),
                idempotency_key=IdempotencyKey("ledger-choice"),
            )
            assert isinstance(replied, Success), replied
            await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: all(
                    item.outcome is not None for item in state.delegations
                ),
                what="the delegation to end",
            )
            inference.answer_when("what-is-left", "Nothing is left.")
            await post_directed_message(host, personal_id, "what-is-left")
            await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: any(
                    note.text == "Nothing is left." for note in state.code_runs.notes
                ),
                what="Personal to answer after the delegation ended",
            )
            last = _current_state_at(inference, "what-is-left")
            _, found, shown = last.partition(f"[workspace:{ledger}]")
            assert found
            assert f"delegated {delegation.work_item_id}" not in shown


__all__: list[str] = []
