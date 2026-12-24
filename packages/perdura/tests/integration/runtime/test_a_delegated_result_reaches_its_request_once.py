"""The files of a delegated task reach Personal with the task's end, once.

Personal opened the Workspace before native execution. Both the end of the
delegation and the notice of a delivered result could wake it. Its code awaits the task: the
result and the file names go there, the person sees one receipt under their
request, and no model turn is spent on announcing it.
"""

import json
import shutil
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
from perdura.infra.persistence.context.layout import context_store_root
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.delegation import DELEGATION_SETTLED
from perdura.kernel.context.result_delivered import CONTEXT_RESULT_DELIVERED
from perdura.kernel.context.state import ContextState
from perdura.kernel.inbox.entries import inbox_entries_named
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_RETAINED = (
    Path(__file__).parents[2] / "fixtures/persisted/delegated_workspace_step_history_1"
)

_DELIVER = """from pathlib import Path
path = Path(me.workspace) / "tracker.html"
path.write_text("<h1>Tracker</h1>")
await item.complete(result="built", files=[path])"""


def _settled(state: ContextState) -> bool:
    """The retained Step-era Run ended."""

    return bool(state.runs) and state.runs[-1].phase is RunPhase.SUCCEEDED


def _answered(state: ContextState) -> bool:
    """The latest native Inference ended and no code waits to run.

    A native Inference is no Run: the Step-era Runs keep the phase they ended in.
    """

    code = state.code_runs
    if not code.admissions or code.active_inference() is not None or code.pending:
        return False
    lifecycle = code.admissions[-1].lifecycle
    return lifecycle is not None and lifecycle.phase is not InferencePhase.QUEUED


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the repr-quoted id of the opened Workspace is inserted into the fixed delegation program.",
)
@pytest.mark.anyio
async def test_a_delivered_file_ends_the_delegation_without_a_second_wake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    identities = json.loads((_RETAINED / "identities.json").read_text())
    personal_id = str(identities["personal_id"])
    workspace_id = str(identities["workspace_id"])
    shutil.copytree(_RETAINED / "instance", tmp_path, dirs_exist_ok=True)
    # The fixture's empty owned directories have no tracked files.
    for owner in (personal_id, workspace_id):
        directory = context_store_root(tmp_path, ContextId(owner))
        for name in ("workspace", "shared", "resources"):
            (directory / name).mkdir(exist_ok=True)

    with DelegatedWorkInference(tasks={"build-tracker": _DELIVER}) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            state = host_server_state(host.app)
            inference.answer_when(
                "make-the-app",
                execute_python_turn(
                    "Delegate it.",
                    f"app = await me.get({workspace_id!r}).delegate('build-' + 'tracker')\n"
                    "print(await app, app.result)\n"
                    "from pathlib import Path\n"
                    f"channel = me.get({str(operator_channel_id(ContextId(personal_id)))!r})\n"
                    "(sent, *_) = (await channel.messages())['messages']\n"
                    "print([Path(file['path']).read_text() for file in sent['attachments']])",
                ),
            )
            for _ in range(3):
                inference.enqueue_response("The app is ready.")
            assert await personal_context_id(host) == personal_id
            before = await state.services.runtime.snapshot(ContextId(personal_id))
            old_workspace = await state.services.runtime.snapshot(
                ContextId(workspace_id)
            )
            assert old_workspace.record.parent_context_id == ContextId(personal_id)
            assert _settled(before) and _settled(old_workspace)
            assert before.steps and old_workspace.steps
            assert not before.code_runs.records and not old_workspace.code_runs.records
            request = await post_directed_message(host, personal_id, "make-the-app")

            def answered(current: ContextState) -> bool:
                return bool(
                    current.delegations and current.delegations[0].outcome
                ) and _answered(current)

            personal = await wait_for_context_state(
                state,
                context_id=personal_id,
                predicate=answered,
                what="Personal's code to receive the result",
            )
            workspace = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=_answered,
                what="the Workspace to go idle",
            )

            personal_history = await state.services.runtime.snapshot(
                ContextId(personal_id)
            )
            workspace_history = await state.services.runtime.snapshot(
                ContextId(workspace_id)
            )
            assert personal_history.steps == before.steps
            assert workspace_history.steps == old_workspace.steps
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
            # The same code opened the file through the message that carries it.
            assert "<h1>Tracker</h1>" in answering
            (receipt,) = (
                message
                for message in personal.communication.all_messages()
                if str(message.reply_to) == request and message.code_run_id is None
            )
            assert isinstance(receipt.content, TextMessageContent)
            assert receipt.content.text == "built"
            assert [item.name for item in receipt.attachments] == ["tracker.html"]
            assert inbox_entries_named(personal, CONTEXT_RESULT_DELIVERED) == ()
            assert personal.runs == before.runs
            assert (
                len(personal.code_runs.admissions)
                == len(before.code_runs.admissions) + 1
            )
            # The awaiting code is the recorded consumer of the result, although
            # it arrived while the inference that ran the code was in flight.
            (result,) = (
                item
                for item in personal.inbox.all_entries()
                if personal.inbox.get(item.message_id).meta.name == DELEGATION_SETTLED
            )
            assert result.claimed_by is not None
            assert result.claimed_by.kind is InputClaimKind.CODE
