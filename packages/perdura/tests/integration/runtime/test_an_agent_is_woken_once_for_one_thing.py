"""An Agent that is made and given something to do is asked once for it.

A real Host makes Agents through the calls of a scripted model, and every
request that names the new Agent is counted. Its instructions open it, and what
it is given arrives a moment later, before its first prompt is built or after:
an Inference takes what its prompt shows, and only what it could not show wakes
the Agent again.
"""

import ast
import json
from pathlib import Path
from threading import Event

import anyio
import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    input_text,
    instructed_with,
)
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.bootstrap.context_inference_facts import ContextInferenceFacts
from perdura.kernel.execution.inference_prompt import InferenceFacts
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_HOLD_SECONDS = 60.0
_DONE = "await item.complete(result='done')"

_KEEPER = "Keep the ledger."
_HELPER = "Count the entries."

_OPEN_AND_DELEGATE = f"""keeper = await workspace.open({_KEEPER!r})
item = await keeper.delegate('ledger-' + 'task')
[str(keeper.context_id), await item]"""

_OPEN_AND_SEND = f"""keeper = await workspace.open({_KEEPER!r})
await keeper.send('ledger-' + 'note')
[str(keeper.context_id)]"""

# A 1x1 PNG.
_PICTURE = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9Q"
    "DwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
_OPEN_AND_SEND_A_PICTURE = f"""import base64
from pathlib import Path
Path('receipt.png').write_bytes(base64.b64decode({_PICTURE!r}))
keeper = await workspace.open({_KEEPER!r})
await keeper.send('ledger-' + 'note')
await keeper.send('The receipt.', files=['receipt.png'])
[str(keeper.context_id)]"""

_MAKE_A_HELPER = f"""helper = await agents.create({_HELPER!r})
count = await helper.delegate('count-' + 'task')
await item.complete(result=[str(helper.context_id), await count])"""


def _requests_of(inference: QueuedInferenceServer, instructions: str) -> int:
    return sum(
        instructed_with(payload, instructions)
        for payload in inference.received_payloads
    )


async def _ask_personal(host: LaneHost, text: str) -> ContextView:
    personal = await personal_context_id(host)
    await post_directed_message(host, personal, text)
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=personal,
        predicate=lambda state: bool(state.code_run_ends),
        what="Personal's code to end",
    )


async def _at_rest(host: LaneHost, context_id: str) -> ContextView:
    """The Agent with nothing left that would wake it."""

    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: (
            bool(state.inferences)
            and state.active_inference is None
            and not state.open_code_runs
            and not any(entry.unowned for entry in state.inputs)
        ),
        what="the Agent to have read everything",
    )


def _result(state: ContextView) -> list[str]:
    value = state.code_run_ends[-1].value_excerpt
    assert value is not None, state.code_run_ends[-1]
    return ast.literal_eval(value)


def _give_while_the_first_prompt_is_built(
    host: LaneHost, monkeypatch: pytest.MonkeyPatch, personal: str, messages: int = 1
) -> None:
    """Hand over once the opening is admitted, and build its prompt only then.

    A busy machine reaches this order by itself, as the opening is admitted
    before the code that made the Agent goes on.
    """

    server = host_server_state(host.app)

    def after_the_admission(name: str) -> None:
        hand_over = getattr(ContextConversationDispatcher, name)

        async def hand_over_later(
            self, context_id, origin, operation_id, request, attach=None
        ):
            await wait_for_context_state(
                server,
                context_id=request.context_id,
                predicate=lambda state: bool(state.inferences),
                what="the admission of the opening",
            )
            return await hand_over(
                self, context_id, origin, operation_id, request, attach
            )

        monkeypatch.setattr(ContextConversationDispatcher, name, hand_over_later)

    after_the_admission("send_from_code_operation")
    after_the_admission("delegate_from_code_operation")
    gather = ContextInferenceFacts.__call__

    async def gather_after_the_task(
        self: ContextInferenceFacts, context_id: ContextId, *args, **kwargs
    ) -> InferenceFacts:
        if str(context_id) != personal:
            await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: (
                    sum(entry.channel_id is not None for entry in state.inputs)
                    >= messages
                ),
                what="what the Agent is given",
            )
        return await gather(self, context_id, *args, **kwargs)

    monkeypatch.setattr(ContextInferenceFacts, "__call__", gather_after_the_task)


@pytest.mark.parametrize("arrives", ["as-it-comes", "while-the-prompt-is-built"])
@pytest.mark.parametrize(
    ("given", "asked"),
    [
        # The request that runs its code, and the one that reads the result.
        ("delegated", {_KEEPER: 2}),
        ("sent", {_KEEPER: 1}),
        # The result of the helper wakes the keeper no second time: its code waits.
        ("helper", {_KEEPER: 2, _HELPER: 2}),
    ],
)
async def test_an_agent_given_something_is_asked_once_for_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    given: str,
    asked: dict[str, int],
    arrives: str,
) -> None:
    with DelegatedWorkInference(
        execute_python_turn(
            "Open it.", _OPEN_AND_SEND if given == "sent" else _OPEN_AND_DELEGATE
        ),
        *("Noted.",) * 12,
        tasks={
            "ledger-task": _MAKE_A_HELPER if given == "helper" else _DONE,
            "count-task": _DONE,
        },
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            if arrives == "while-the-prompt-is-built":
                _give_while_the_first_prompt_is_built(
                    host, monkeypatch, await personal_context_id(host)
                )
            made = _result(await _ask_personal(host, "Open my ledger"))
            agents = [made[0], made[1][0]] if given == "helper" else [made[0]]
            rested = [await _at_rest(host, agent) for agent in agents]
    assert {
        instructions: _requests_of(inference, instructions) for instructions in asked
    } == asked
    for state in rested:
        (only,) = state.inferences
        # It answers what it was given, as if that had waited from the start.
        assert only.communication_origin is not None


async def test_a_picture_that_came_with_another_message_is_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One Inference answers both messages, so its request carries the picture."""

    with QueuedInferenceServer(
        (
            execute_python_turn("Open it.", _OPEN_AND_SEND_A_PICTURE),
            *("Noted.",) * 12,
        )
    ) as inference:
        await configure_local_provider(
            tmp_path, inference.port, monkeypatch, model_name="gpt-4o"
        )
        async with open_lane_host(tmp_path) as host:
            personal = await personal_context_id(host)
            _give_while_the_first_prompt_is_built(
                host, monkeypatch, personal, messages=2
            )
            (keeper,) = _result(await _ask_personal(host, "Open my ledger"))
            state = await _at_rest(host, keeper)
    (only,) = state.inferences
    assert len(only.additional_input_ids) == 1
    (request,) = (
        payload
        for payload in inference.received_payloads
        if instructed_with(payload, _KEEPER)
    )
    assert "data:image/png;base64," in json.dumps(request)


class _HeldAtTheTask(DelegatedWorkInference):
    """Holds the request that shows the task until the test lets it go."""

    def __init__(self, *responses: ScriptedTurn) -> None:
        super().__init__(*responses, tasks={"ledger-task": _DONE})
        self.asked = Event()
        self.answer = Event()

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if "ledger-task" in input_text(request.payload) and not self.asked.is_set():
            self.asked.set()
            assert self.answer.wait(_HOLD_SECONDS)
        return super()._answer_outside_the_script(request)


async def test_what_arrives_after_the_prompt_was_built_wakes_the_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _HeldAtTheTask(
        execute_python_turn("Open it.", _OPEN_AND_DELEGATE), *("Noted.",) * 12
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            personal = await personal_context_id(host)
            await post_directed_message(host, personal, "Open my ledger")
            assert await anyio.to_thread.run_sync(inference.asked.wait, _HOLD_SECONDS)
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal,
                predicate=lambda state: bool(state.delegations),
                what="the delegation",
            )
            keeper = str(state.delegations[0].receiver_context_id)
            later = await post_directed_message(host, keeper, "Is it balanced?")
            inference.answer.set()
            state = await _at_rest(host, keeper)
    _, second = state.inferences
    assert second.communication_origin is not None
    assert second.communication_origin.message_id == later
    assert _requests_of(inference, _KEEPER) == 3
