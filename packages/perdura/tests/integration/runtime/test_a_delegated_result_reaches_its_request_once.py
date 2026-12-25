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
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import configure_local_provider, execute_python_turn
from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.infra.persistence.context.layout import context_store_root
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.delegation import DELEGATION_SETTLED
from perdura.kernel.context.result_delivered import CONTEXT_RESULT_DELIVERED
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_RETAINED = (
    Path(__file__).parents[2] / "fixtures/persisted/released_step_work_1/delegated"
)

_DELIVER = """from pathlib import Path
path = Path(me.workspace) / "tracker.html"
path.write_text("<h1>Tracker</h1>")
await item.complete(result="built", files=[path])"""


def _settled(state: ContextView) -> bool:
    """The released Run ended, and the upgrade made it an ended Inference."""

    admissions = state.inferences
    return (
        bool(admissions)
        and all(item.origin.run_id is not None for item in admissions)
        and admissions[-1].lifecycle is not None
        and admissions[-1].lifecycle.phase is InferencePhase.SUCCEEDED
    )


def _answered(state: ContextView) -> bool:
    """The latest native Inference ended and no code waits to run.

    A native Inference is no Run: the Step-era Runs keep the phase they ended in.
    """

    if (
        not state.inferences
        or state.active_inference is not None
        or state.open_code_runs
    ):
        return False
    lifecycle = state.inferences[-1].lifecycle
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
    (workspace_id,) = (str(owner) for owner in identities["workspace_ids"])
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
            before = await view_context(state.services.runtime, ContextId(personal_id))
            old_workspace = await view_context(
                state.services.runtime, ContextId(workspace_id)
            )
            assert old_workspace.record.parent_context_id == ContextId(personal_id)
            assert _settled(before) and _settled(old_workspace)
            # Each Step the released build ran is a settled CodeRun now.
            assert before.code_runs and old_workspace.code_runs
            request = await post_directed_message(host, personal_id, "make-the-app")

            def answered(current: ContextView) -> bool:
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

            personal_history = await view_context(
                state.services.runtime, ContextId(personal_id)
            )
            workspace_history = await view_context(
                state.services.runtime, ContextId(workspace_id)
            )
            for history, earlier in (
                (personal_history, before),
                (workspace_history, old_workspace),
            ):
                kept = history.code_runs[: len(earlier.code_runs)]
                assert kept == earlier.code_runs
            assert [version.ref.name for version in workspace.results] == [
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
                for message in personal.messages
                if str(message.reply_to) == request and message.code_run_id is None
            )
            assert isinstance(receipt.content, TextMessageContent)
            assert receipt.content.text == "built"
            assert [item.name for item in receipt.attachments] == ["tracker.html"]
            assert personal.inputs_named(CONTEXT_RESULT_DELIVERED) == ()
            assert len(personal.inferences) == len(before.inferences) + 1
            # The awaiting code is the recorded consumer of the result, although
            # it arrived while the inference that ran the code was in flight.
            (result,) = (
                item
                for item in personal.inputs
                if personal.find_input(item.message_id).meta.name == DELEGATION_SETTLED
            )
            assert result.claimed_by is not None
            assert result.claimed_by.kind is InputClaimKind.CODE
