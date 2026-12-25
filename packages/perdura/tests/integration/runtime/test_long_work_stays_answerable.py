"""An Agent answers on, however long the work is that it was given or gave itself.

A real Host runs a Workspace and its helper; the model's turns are scripted.
What the product accepted is shown shortened where it is long, and the Agent
reads the whole of it with the call the mark names.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    post_directed_message,
)
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    code_tool_turn,
    configure_local_provider,
    execute_python_turn,
    scripted_inference,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_TASK = "weigh-the-letters"
_ONE_LONG = "inputs={'a': 'A' * 199990}"
_TWO_LONG = (
    "inputs={'a': 'A' * 120000}, returns={'type': 'object', "
    "'properties': {'a': {'type': 'integer', 'description': 'R' * 120000}}}"
)
# The receiver reads its whole request and returns how long it is.
_WEIGHS = (
    "(kept,) = (await me.history(refs=[item.work_item_id]))['items']\n"
    "asked = kept['work_item']['delegation']\n"
    "size = len(asked['inputs']['a']) + len(str(asked.get('returns') or ''))\n"
    "await item.complete(result={'a': size})"
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Both argument lists are literals of this module; the program starts no process.",
)
def _delegates(arguments: str) -> str:
    return (
        "helper = await agents.create('Weigh what you get')\n"
        f"item = await helper.delegate('weigh-' + 'the-letters', {arguments})\n"
        "ended = await item\n"
        "print('weighed', ended)"
    )


def _shown(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False)


@pytest.mark.parametrize(
    ("arguments", "least"),
    [(_ONE_LONG, 199_990), (_TWO_LONG, 240_000)],
    ids=("inputs", "inputs-and-returns"),
)
async def test_a_receiver_works_on_a_long_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: str, least: int
) -> None:
    with DelegatedWorkInference(*("Noted.",) * 12, tasks={_TASK: _WEIGHS}) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            inference.answer_when(
                "Weigh them",
                execute_python_turn("Hand it over.", _delegates(arguments)),
            )
            workspace = await permitted_workspace_context(host)
            await post_directed_message(host, workspace, "Weigh them")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=workspace,
                predicate=lambda state: bool(state.code_run_ends),
                what="the helper's result to reach the waiting code",
            )
    (ended,) = state.code_run_ends
    assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
    (delegation,) = state.delegations
    assert delegation.outcome is not None
    weighed = int("".join(filter(str.isdigit, ended.stdout_tail.partition("'a'")[2])))
    assert weighed >= least


async def test_an_agent_answers_on_with_a_long_goal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    creates = code_tool_turn(
        "Taking it on.",
        "item = await work.create('G' * 199990, done_when='x')\nitem.work_item_id",
    )
    reads = code_tool_turn(
        "Reading it whole.",
        "(kept,) = (await me.history(refs=[item.work_item_id]))['items']\n"
        "len(kept['work_item']['goal'])",
    )
    async with scripted_inference(
        tmp_path, monkeypatch, [creates, *["Noted."] * 8]
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "Take it on")
            inference.answer_when("How long is it?", reads)
            await converse(host, workspace, "How long is it?")

            def read(state: ContextView) -> bool:
                return len(state.code_run_ends) == 2

            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=workspace,
                predicate=read,
                what="the code that reads the goal to end",
            )
            assert state.code_run_ends[-1].value_excerpt == "199990"
            prompts = [_shown(request) for request in inference.received_payloads]
    # The reminder of the open work names it too, and neither shows it whole.
    assert any("characters omitted; next: await me.history(refs=" in p for p in prompts)
    assert not any("G" * 100_000 in prompt for prompt in prompts)


async def test_a_long_message_is_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ["Noted."] * 6):
        async with open_lane_host(tmp_path) as host:
            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "M" * 250_000)
            await converse(host, workspace, "And now?")
