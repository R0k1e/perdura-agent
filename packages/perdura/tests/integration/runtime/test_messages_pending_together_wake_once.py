"""Messages pending together wake one inference, which answers each of them.

Two messages arrive while an inference is held open. When it ends, the first
message's inference claims the second beside it, so the second wakes no
inference of its own, and the code that inference runs replies to each
message on its own.
"""

from dataclasses import dataclass
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.native_inference_inputs import native_current_inputs
from helpers.queued_inference import (
    QueuedInferenceServer,
    code_tool_turn,
    scripted_inference,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.context.state import ContextState

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]

_HOLD_SECONDS = 60.0
_ANSWERED = "Both questions are answered."


@dataclass(frozen=True)
class _Together:
    state: ContextState
    inference: QueuedInferenceServer
    first: str
    second: str


def _pending(state: ContextState, *message_ids: str) -> bool:
    pending = {
        str(item.source_message_id)
        for item in state.inbox.all_entries()
        if item.unowned
    }
    return set(message_ids) <= pending


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Accepts two Message IDs as repr-quoted data and replies to each.",
)
def _reply_to_each_program(first: str, second: str) -> str:
    """Answer each of two messages with a reply anchored to it."""

    return (
        f"await me.dashboard.send('Four.', reply_to={first!r})\n"
        f"await me.dashboard.send('Six.', reply_to={second!r})"
    )


async def _two_messages_during_an_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> _Together:
    async with scripted_inference(tmp_path, monkeypatch, ("",)) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            server = host_server_state(host.app)
            inference.hold_first_response()
            await post_directed_message(host, context, "Start with this.")
            assert await anyio.to_thread.run_sync(
                inference.first_response_requested.wait, _HOLD_SECONDS
            )
            first = await post_directed_message(host, context, "What is two plus two?")
            second = await post_directed_message(host, context, "And three plus three?")
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: _pending(state, first, second),
                what="both messages to wait beside the open inference",
            )
            # Loading the script releases the held request.
            inference.load(
                (
                    "Started.",
                    code_tool_turn(
                        "Answer each question.",
                        _reply_to_each_program(first, second),
                    ),
                    _ANSWERED,
                    "Nothing more.",
                )
            )
            state = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: any(
                    note.text == _ANSWERED for note in state.code_runs.notes
                ),
                what="the inference that answers both questions to end",
            )
            return _Together(state, inference, first, second)


async def test_two_messages_pending_together_wake_one_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    together = await _two_messages_during_an_inference(tmp_path, monkeypatch)
    state = together.state
    (_, second) = state.code_runs.admissions
    assert second.communication_origin is not None
    inbox = {
        str(item.source_message_id): item.message_id
        for item in state.inbox.all_entries()
    }
    assert {second.origin.input_message_id, *second.additional_input_ids} == {
        inbox[together.first],
        inbox[together.second],
    }
    assert together.inference.unserved_turns == 1


async def test_each_message_claimed_together_gets_its_own_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    together = await _two_messages_during_an_inference(tmp_path, monkeypatch)
    state = together.state
    # The inference's input names both messages it claimed.
    named = {
        str(item.get("message_id"))
        for current in native_current_inputs(together.inference)[1:]
        for item in (current, *current.get("claimed", ()))
        if isinstance(item, dict)
    }
    assert {together.first, together.second} <= named
    own = context_endpoint_id(state.record.context_id)
    assert [
        (str(message.reply_to), getattr(message.content, "text", None))
        for message in state.communication.all_messages()
        if message.sender_endpoint_id == own
    ] == [(together.first, "Four."), (together.second, "Six.")]
