"""A message the inference's own code read wakes no inference of its own.

A question ends an inference's wait on its code. The inference's next code
reads the question with `me.get` and answers it, so when the inference ends
the question is consumed: no second inference is admitted for it. A message
that arrives after the inference's last model request was not read by that
inference, and it still wakes the next one.
"""

import json
import threading
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import (
    answered,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    code_tool_turn,
    configure_local_provider,
)
from perdura.abi.execution.run_inbox_delivery import InputClaimKind

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]

_RUNS_ON = "import asyncio\nawait asyncio.Event().wait()"
_HOLD_SECONDS = 60.0


def _last_code_result(payload: object) -> dict[str, object] | None:
    """The code tool result a request ends with, if it ends with one."""

    if not isinstance(payload, dict):
        return None
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return None
    last = messages[-1]
    if not isinstance(last, dict) or last.get("role") != "tool":
        return None
    content = last.get("content")
    if not isinstance(content, str):
        return None
    body = json.loads(content)
    return body if isinstance(body, dict) else None


class _ReadsTheQuestion(QueuedInferenceServer):
    """Read what ended the wait, then hold the inference's last request."""

    def __init__(self, responses: tuple[ScriptedTurn, ...]) -> None:
        super().__init__(responses)
        self.read: str | None = None
        self.last_request = threading.Event()
        self.release = threading.Event()

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        result = _last_code_result(request.payload)
        waiting = None if result is None else result.get("messages_waiting")
        if isinstance(waiting, list) and waiting and self.read is None:
            self.read = str(waiting[0])
            return code_tool_turn(
                "Read and answer the question.",
                f"await me.get({self.read!r}).reply('It runs on.')",
            )
        if (
            result is not None
            and "outcome" in result
            and self.read is not None
            and not self.last_request.is_set()
        ):
            self.last_request.set()
            assert self.release.wait(_HOLD_SECONDS)
        return super()._answer_outside_the_script(request)


async def test_a_question_read_by_code_wakes_no_second_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    script = (
        code_tool_turn("Run the long job.", _RUNS_ON, wait=600.0),
        "The question is answered.",
        "The later message is read.",
        "Nothing more.",
    )
    with _ReadsTheQuestion(script) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            context = await personal_context_id(host)
            server = host_server_state(host.app)
            await post_directed_message(host, context, "Start the long job")
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: bool(state.code_runs.running),
                what="the waited code to run",
            )
            question = await post_directed_message(host, context, "How far is it?")
            assert await anyio.to_thread.run_sync(
                inference.last_request.wait, _HOLD_SECONDS
            )
            later = await post_directed_message(host, context, "One more thing")
            inference.release.set()
            state = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: answered(state, later),
                what="an inference for the message after the last request",
            )
            assert inference.read == question
            assert not answered(state, question)
            (first, second) = state.code_runs.admissions
            assert first.lifecycle is not None
            (read,) = [
                item
                for item in state.conversation_inputs
                if item.source_message_id == question
            ]
            assert read.claimed_by is not None
            assert read.claimed_by.kind is InputClaimKind.INFERENCE
            assert read.claimed_by.consumer_id == str(first.origin.operation_id)
            assert second.additional_input_ids == ()
            assert inference.unserved_turns == 1
