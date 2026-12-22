"""Personal reads idle once a delegated job is delivered and announced.

The workspace completes its delegated work with a file and goes idle. The
delegation result admits Personal's second Inference, which tells the person
and thanks the workspace. The workspace acknowledges without a third Personal
Inference, and the automatic names contain no Host path.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import (
    personal_context_id,
    post_directed_message,
)
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    NamingAnswer,
    code_tool_turn,
    configure_local_provider,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_HAND_OFF = code_tool_turn(
    "Hand the comparison to a workspace.",
    'job = await workspace.open("Write the framework " + "comparison.")\n'
    "child = await job.delegate('compare-' + 'frameworks')",
)
_CHILD_DELIVERS = """from pathlib import Path
path = Path(me.workspace) / "framework-comparison.md"
path.write_text("# Comparison\\n")
await item.complete(result="Framework comparison", files=[path])
print("Comparison child completed its code")"""
_ANNOUNCE_AND_THANK = code_tool_turn(
    "Tell the person and thank the workspace.",
    """listed = await workspace.list(include_archived=True)
await me.dashboard.send("The comparison is ready.")
await listed[0].send("Thanks, the person" + " has it.")""",
)


def _named_automatically(state: ContextState, run: RunRecord) -> bool:
    """The person's request and any message-started Run get names."""

    return state.runs[0] is run or run.invocation.communication_origin is not None


async def _progress(host: LaneHost, context_id: str) -> dict:
    response = await host.http.get(f"/ui-api/v1/contexts/{context_id}/progress")
    assert response.status_code == 200, response.text
    return response.json()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed child program waits for a repr-quoted test release path.",
)
async def test_a_delivered_and_forwarded_handoff_reads_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    release = tmp_path / "release"
    waits = f"""import asyncio
from pathlib import Path
while not Path({str(release)!r}).exists():
    await asyncio.sleep(0.05)
"""
    with DelegatedWorkInference(
        _HAND_OFF,
        "The comparison is delegated.",
        _ANNOUNCE_AND_THANK,
        "Ready for another request.",
        tasks={"compare-frameworks": waits + _CHILD_DELIVERS},
    ) as inference:
        # The opened workspace's own first inference only waits for its task.
        inference.answer_when(
            "Write the framework comparison.", "Ready for the comparison request."
        )
        inference.answer_when(
            "Comparison child completed its code", "Comparison delivered."
        )
        inference.answer_when("Thanks, the person has it.", "Thanks received.")
        await configure_local_provider(root, inference.port, monkeypatch)
        for label in (
            "Compare frameworks",
            "Write the comparison",
            "Comparison delivered",
            "Thanks received",
            "Spare",
        ):
            inference.naming_answers.append(NamingAnswer(run_name=label))
        async with open_lane_host(root) as host:
            personal_id = await personal_context_id(host)
            await post_directed_message(
                host, personal_id, "Compare two frameworks for me."
            )
            opened = await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase
                in {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED},
                what="Personal's initial inference to finish before the delegated result arrives",
            )
            assert opened.runs[-1].phase is RunPhase.SUCCEEDED
            (opening_code,) = opened.code_runs.settled
            assert opening_code.outcome is CodeRunOutcome.SUCCEEDED, (
                opening_code.traceback
            )
            assert any(
                note.text == "The comparison is delegated."
                for note in opened.code_runs.notes
            )
            release.touch()
            parked = await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal_id,
                predicate=lambda state: any(
                    note.text == "Ready for another request."
                    for note in state.code_runs.notes
                )
                and all(run.phase is RunPhase.SUCCEEDED for run in state.runs)
                and all(
                    state.recorded_name(run.invocation.run_id) is not None
                    for run in state.runs
                    if _named_automatically(state, run)
                ),
                what="Personal to finish and name its Inferences once the delivery is announced",
            )
            server = host_server_state(host.app)
            (workspace_id,) = (
                str(entry.intent.context_id)
                for entry in server.services.runtime.state.contexts.entries
                if entry.intent.parent_context_id == ContextId(personal_id)
            )
            await wait_for_context_state(
                server,
                context_id=workspace_id,
                predicate=lambda state: any(
                    note.text == "Thanks received." for note in state.code_runs.notes
                ),
                what="the workspace to conclude its reply after being thanked",
            )
            # Concluding the child's answer must not start another Personal inference.
            parked = await server.services.runtime.snapshot(ContextId(personal_id))
            progress = await _progress(host, personal_id)
            detail = [
                (run["phase"], run["name"], run["name_source"])
                for run in progress["runs"]
            ]
            assert all(run["phase"] == "succeeded" for run in progress["runs"]), detail
            assert progress["code_execution"] is None
            assert progress["pending_requests"] == []
            assert progress["continuation_conditions"] == []
            assert progress["attention_run_id"] is None
            named = {
                str(run.invocation.run_id): _named_automatically(parked, run)
                for run in parked.runs
            }
            # Progress lists one Run per phase; the record holds both.
            assert len(parked.runs) == 2, detail
            assert sum(named.values()) == 1, detail
            assert [run["name_source"] for run in progress["runs"]] == [
                "auto" if named[run["run_id"]] else None for run in progress["runs"]
            ], detail
            assert not any("/" in run["name"] for run in progress["runs"]), detail
