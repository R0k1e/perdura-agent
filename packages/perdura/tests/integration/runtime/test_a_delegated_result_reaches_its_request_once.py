"""The files of a delegated task reach Personal with the task's end, once.

Personal opened the Workspace, so both the end of the delegation and the
notice of a delivered result could wake it. Its code awaits the task: the
result and the file names go there, the person sees one receipt under their
request, and no model turn is spent on announcing it.
"""

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import configure_local_provider, execute_python_turn
from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.delegation import DELEGATION_SETTLED
from perdura.kernel.context.result_delivered import CONTEXT_RESULT_DELIVERED
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_DELIVER = """from pathlib import Path
path = Path(me.workspace) / "tracker.html"
path.write_text("<h1>Tracker</h1>")
await item.complete(result="built", files=[path])"""


def _settled(state: ContextState) -> bool:
    return bool(state.runs) and state.runs[-1].phase is RunPhase.SUCCEEDED


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the repr-quoted id of the opened Workspace is inserted into the fixed delegation program.",
)
@pytest.mark.anyio
async def test_a_delivered_file_ends_the_delegation_without_a_second_wake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with DelegatedWorkInference(tasks={"build-tracker": _DELIVER}) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        # `workspace.open` is bound on the Step runtime only.
        inference.answer_when(
            "open-a-workspace",
            execute_python_turn(
                "Open it.", "await workspace.open('tracker-' + 'owner')\nreturn"
            ),
        )
        inference.answer_when(
            "tracker-owner", execute_python_turn("Nothing to do yet.", "return")
        )
        async with open_lane_host(tmp_path) as host:
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "open-a-workspace")
            state = host_server_state(host.app)
            await wait_for_context_state(
                state,
                context_id=personal_id,
                predicate=_settled,
                what="Personal to open the Workspace",
            )
            (workspace_id,) = (
                str(entry.intent.context_id)
                for entry in state.services.runtime.state.contexts.entries
                if entry.intent.parent_context_id == ContextId(personal_id)
            )
            await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_settled,
                what="the Workspace's opening execution",
            )

        monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
        async with open_lane_host(tmp_path) as host:
            state = host_server_state(host.app)
            inference.answer_when(
                "make-the-app",
                execute_python_turn(
                    "Delegate it.",
                    f"app = await me.get({workspace_id!r}).delegate('build-' + 'tracker')\n"
                    "print(await app, app.result)",
                ),
            )
            for _ in range(3):
                inference.enqueue_response("The app is ready.")
            before = await state.services.runtime.current(ContextId(personal_id))
            request = await post_directed_message(host, personal_id, "make-the-app")

            def answered(current: ContextState) -> bool:
                return (
                    bool(current.delegations and current.delegations[0].outcome)
                    and not current.code_runs.pending
                    and _settled(current)
                )

            personal = await wait_for_context_state(
                state,
                context_id=personal_id,
                predicate=answered,
                what="Personal's code to receive the result",
            )
            workspace = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=lambda current: not current.code_runs.pending
                and _settled(current),
                what="the Workspace to go idle",
            )

            assert [version.ref.name for version in workspace.results.versions] == [
                "tracker.html"
            ]
            # The model reads what its code printed: the result and the file.
            answering = next(
                json.dumps(payload["messages"][-1])
                for payload in reversed(inference.received_payloads)
                if "built" in json.dumps(payload["messages"][-1])
            )
            assert "tracker.html" in answering
            (receipt,) = (
                message
                for message in personal.communication.messages
                if str(message.reply_to) == request and message.code_run_id is None
            )
            assert isinstance(receipt.content, TextMessageContent)
            assert receipt.content.text == "built"
            assert [item.name for item in receipt.attachments] == ["tracker.html"]
            assert personal.inbox.frames_named(CONTEXT_RESULT_DELIVERED) == ()
            assert len(personal.runs) == len(before.runs) + 1
            # The awaiting code is the recorded consumer of the result, although
            # it arrived while the inference that ran the code was in flight.
            (result,) = (
                item
                for item in personal.conversation_inputs
                if personal.inbox.frame(item.message_id).meta.name == DELEGATION_SETTLED
            )
            assert result.claimed_by is not None
            assert result.claimed_by.kind is InputClaimKind.CODE
