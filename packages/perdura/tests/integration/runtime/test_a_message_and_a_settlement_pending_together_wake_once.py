"""A message and a settlement pending together wake one inference.

A person's message ends an inference's wait on its code, and the code settles
outside the window before that inference ends. When it ends, both inputs are
pending: the message's inference reads the settlement beside it, so neither
wakes an inference of its own.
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
    SCRIPTED_MODEL_ID,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    code_tool_turn,
    configure_local_provider,
)
from perdura.kernel.context.code_run_state import CODE_RUN_SETTLED
from perdura.kernel.context.state import ContextState
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk._generated.models import Folder
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]

_HOLD_SECONDS = 60.0
# Code that ends only once the test lets it, by creating a file.
_ENDS_WHEN_LET = """import asyncio
while not (me.workspace / "settle").exists():
    await asyncio.sleep(0.01)
'done'
"""


def _ends_with_waiting(payload: object) -> bool:
    """Whether a request ends with a code result a message cut short."""

    if not isinstance(payload, dict):
        return False
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return False
    last = messages[-1]
    if not isinstance(last, dict) or last.get("role") != "tool":
        return False
    content = last.get("content")
    return isinstance(content, str) and "messages_waiting" in json.loads(content)


class _HoldsTheCutShortTurn(QueuedInferenceServer):
    """Hold the request after the message ended the wait until released."""

    def __init__(self, responses: tuple[ScriptedTurn, ...]) -> None:
        super().__init__(responses)
        self.reached = threading.Event()
        self.release = threading.Event()

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if _ends_with_waiting(request.payload) and not self.reached.is_set():
            self.reached.set()
            assert self.release.wait(_HOLD_SECONDS)
        return super()._answer_outside_the_script(request)


def _settlement_frames(state: ContextState) -> tuple[str, ...]:
    return tuple(
        str(frame.message_id)
        for frame in state.inbox.all_entries()
        if frame.meta.name == CODE_RUN_SETTLED
    )


async def test_a_message_and_a_settlement_pending_together_wake_one_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = (
        code_tool_turn("Run the job.", _ENDS_WHEN_LET, wait=600.0),
        "The question is read next.",
        "The job is done and the question answered.",
        "Nothing more.",
    )
    with _HoldsTheCutShortTurn(script) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            await personal_context_id(host)
            server = host_server_state(host.app)
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Run the job",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=[],
                        folder=Folder(root=str(workspace)),
                    ),
                ),
                idempotency_key=IdempotencyKey("settlement-beside-a-message"),
            )
            assert isinstance(created, Success), created
            context = str(created.unwrap().context_id)
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: bool(state.code_runs.running),
                what="the waited code to run",
            )
            question = await post_directed_message(host, context, "Is it done?")
            assert await anyio.to_thread.run_sync(inference.reached.wait, _HOLD_SECONDS)
            # The code settles only after the message ended its wait.
            (workspace / "settle").touch()
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: bool(state.code_runs.settled),
                what="the code to settle outside its window",
            )
            inference.release.set()
            state = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: answered(state, question),
                what="an inference for the question",
            )
            (first, second) = state.code_runs.admissions
            (settled,) = state.code_runs.settled
            assert not settled.claimed_inline
            (frame,) = _settlement_frames(state)
            assert first.lifecycle is not None
            assert second.communication_origin is not None
            assert [str(item) for item in second.additional_input_ids] == [frame]
            assert inference.unserved_turns == 1
