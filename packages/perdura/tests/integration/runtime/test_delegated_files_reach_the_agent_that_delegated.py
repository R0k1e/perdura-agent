"""The files a delegated task delivered reach the Agent that delegated it.

A real Host runs a Workspace whose code delegates to a child Agent, once for a
message from a chat app and once for a timer. Neither has a message on the
Workspace's own channel to answer. Code that awaits the task opens the file at
the path in its result; an Agent that did not wait opens it at the path its next
input names. The child writes in its own folder, which its delegator cannot read.
"""

import json
from pathlib import Path

import pytest
from helpers.attached_im_chat import attach_chat, chat_activation_turns
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.native_inference_inputs import native_input_facts
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ProviderRequest,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
)
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.delegation import DELEGATION_SETTLED
from perdura.kernel.context.state import ContextState
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_CONTENT = "Kept in the child's own folder"
_TASKS = {
    "write-report": f"""path = me.agentdir / "report.txt"
path.write_text({_CONTENT!r})
await item.complete(result="Written", files=[path])"""
}
_DELEGATE = (
    "child = await agents.create('Write reports')\n"
    "task = await child.delegate('write-' + 'report')\n"
)
_OPEN_AWAITED = (
    "from pathlib import Path\nawait task\n"
    "[Path(path).read_text() for path in task.result['attachments']]"
)


class _ReadsItsInput(DelegatedWorkInference):
    """Opens the file that the end of a delegated task names, once."""

    opened = False

    @local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="The path expression comes from the Host's own input and is only read as text.",
    )
    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        content = str(request.payload["messages"][-1]["content"])
        current = content.rsplit("[Input]\n", 1)[-1].lstrip()
        if not self.opened and current.startswith('{"input"'):
            fact = json.JSONDecoder().raw_decode(current)[0]["input"]
            if fact["kind"] == str(DELEGATION_SETTLED):
                self.opened = True
                (path,) = fact["body"]["outcome"]["attachments"]
                return execute_python_turn("Open the file.", f"[({path}).read_text()]")
        return super()._answer_outside_the_script(request)


async def _opened(host: LaneHost, workspace_id: str) -> None:
    def read(state: ContextState) -> bool:
        return any(
            run.value_excerpt == repr([_CONTENT]) for run in state.code_runs.settled
        ) or any(
            run.outcome is not CodeRunOutcome.SUCCEEDED
            for run in state.code_runs.settled
        )

    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=workspace_id,
        predicate=read,
        what="the Workspace's code to open the delivered file",
    )
    assert [
        run.traceback
        for run in state.code_runs.settled
        if run.outcome is not CodeRunOutcome.SUCCEEDED
    ] == []
    (delegation,) = state.delegations
    assert delegation.outcome is not None
    assert [item.name for item in delegation.outcome.attachments] == ["report.txt"]
    # The files are the Agent's to read; nobody is sent them unasked.
    assert not any(
        message.attachments for message in state.communication.all_messages()
    )


@pytest.mark.parametrize("waits", [True, False], ids=["awaited", "told"])
async def test_code_opens_the_files_of_a_task_delegated_for_a_chat_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: bool
) -> None:
    store = tmp_path / "instance"
    transport = ScriptedFeishuTransport(monkeypatch)
    with _ReadsItsInput(
        *chat_activation_turns(transport.chat_id), tasks=_TASKS
    ) as inference:
        await configure_local_provider(store, inference.port, monkeypatch)
        async with open_lane_host(store) as host:
            try:
                chat = await attach_chat(host, inference, transport)
                inference.load(["Noted."] * 12)
                inference.answer_when(
                    "report-please",
                    execute_python_turn(
                        "Delegate it.", _DELEGATE + (_OPEN_AWAITED if waits else "")
                    ),
                )
                await transport.message("ask-report", "report-please")
                await _opened(host, chat.context_id)
            finally:
                inference.release_first_response()
                transport.close()
    told = native_input_facts(inference, kinds={str(DELEGATION_SETTLED)})
    assert bool(told) is not waits


@pytest.mark.parametrize("waits", [True, False], ids=["awaited", "told"])
async def test_code_opens_the_files_of_a_task_delegated_for_a_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: bool
) -> None:
    with _ReadsItsInput(
        execute_python_turn(
            "Set a timer.",
            "await events.subscribe(source=events.source.timer.every(0.2, max_fires=1))\n"
            "'set'",
        ),
        *("Noted.",) * 12,
        tasks=_TASKS,
    ) as inference:
        inference.answer_when(
            "event.fired",
            execute_python_turn(
                "Delegate it.", _DELEGATE + (_OPEN_AWAITED if waits else "")
            ),
        )
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Report on a timer",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("timed-reports"),
            )
            assert isinstance(created, Success), created
            await _opened(host, str(created.unwrap().context_id))
    told = native_input_facts(inference, kinds={str(DELEGATION_SETTLED)})
    assert bool(told) is not waits
