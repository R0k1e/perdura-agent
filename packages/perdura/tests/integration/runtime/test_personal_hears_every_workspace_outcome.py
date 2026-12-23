"""Personal hears a delivered delegated result from a workspace that remains open."""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, configure_local_provider
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_phase import RunPhase
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.delegation import DELEGATION_SETTLED, DelegationSettled
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.result_delivered import CONTEXT_RESULT_DELIVERED
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_HAND_OFF = code_tool_turn(
    "Hand the app to a workspace.",
    'ws = await workspace.open("Build the tiny " + "tracker app.")\n'
    "child = await ws.delegate('build-' + 'tracker')",
)
# The workspace reads only its own folder: the test releases it there.
_WAIT_THEN_DELIVER = """import asyncio
from pathlib import Path
while not Path("release").exists():
    await asyncio.sleep(0.05)
path = Path(me.workspace) / "tracker.html"
path.write_text("<h1>Tracker</h1>")
await item.complete(result="Tracker app", files=[path])
print("Tracker child " + "completed its code")"""


async def test_a_workspace_that_delivers_and_keeps_waiting_reaches_personal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with DelegatedWorkInference(
        _HAND_OFF,
        "The app is delegated.",
        "I read the delivered result.",
        tasks={"build-tracker": _WAIT_THEN_DELIVER},
    ) as inference:
        # The opened workspace's own first inference only waits for its task.
        inference.answer_when(
            "Build the tiny tracker app.", "Ready for the tracker request."
        )
        inference.answer_when(
            "Tracker child completed its code", "The tracker is ready."
        )
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            personal_id = await personal_context_id(host)
            request_id = await post_directed_message(
                host, personal_id, "Build me a tracker app."
            )
            opened = await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: bool(inference_read_facts(state))
                and inference_read_facts(state)[-1].phase
                in {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED},
                what="Personal's initial inference to finish before the delegated result arrives",
            )
            assert inference_read_facts(opened)[-1].phase is RunPhase.SUCCEEDED
            (opening_code,) = opened.code_runs.settled
            assert opening_code.outcome is CodeRunOutcome.SUCCEEDED, (
                opening_code.traceback
            )
            assert any(
                note.text == "The app is delegated." for note in opened.code_runs.notes
            )
            (workspace_id,) = (
                str(entry.intent.context_id)
                for entry in server.services.runtime.state.contexts.entries
                if entry.intent.parent_context_id == ContextId(personal_id)
            )
            (
                context_workspace_root(tmp_path, ContextId(workspace_id)) / "release"
            ).touch()
            personal = await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: any(
                    note.text == "I read the delivered result."
                    for note in state.code_runs.notes
                )
                and bool(state.delegations and state.delegations[0].outcome),
                what="Personal's inference that reads the delivered result",
            )
            workspace = await wait_for_context_state(
                server,
                context_id=workspace_id,
                predicate=lambda state: bool(state.results.versions)
                and not state.code_runs.pending
                and all(
                    run.phase is RunPhase.SUCCEEDED
                    for run in inference_read_facts(state)
                ),
                what="the workspace to have delivered the file and gone idle",
            )
            assert workspace.record.lifecycle is ContextLifecycle.OPEN
            assert [version.ref.name for version in workspace.results.versions] == [
                "tracker.html"
            ]
            (notice,) = personal.inbox.frames_named(DELEGATION_SETTLED)
            delivered = DelegationSettled.model_validate(notice.payload)
            assert str(delivered.receiver_context_id) == workspace_id
            assert any(
                item.phase is RunInboxDeliveryPhase.CONSUMED
                for item in personal.inbox.deliveries_of_message(notice.message_id)
            )
            latest = personal.code_runs.admissions[-1]
            assert notice.message_id in (
                latest.origin.input_message_id,
                *latest.additional_input_ids,
            )
            assert inference_read_facts(personal)[-1].phase is RunPhase.SUCCEEDED
            assert len(inference_read_facts(personal)) == 2
            assert personal.inbox.frames_named(CONTEXT_RESULT_DELIVERED) == ()
            (receipt,) = (
                message
                for message in personal.communication.messages
                if str(message.reply_to) == request_id and message.code_run_id is None
            )
            assert isinstance(receipt.content, TextMessageContent)
            assert receipt.content.text == "Tracker app"
            assert [item.name for item in receipt.attachments] == ["tracker.html"]
