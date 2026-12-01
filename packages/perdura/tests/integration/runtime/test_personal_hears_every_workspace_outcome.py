"""Personal hears every outcome of a workspace it opened.

Personal hands a goal to a workspace and ends its turn. The workspace returns
and Personal is woken by that outcome. The person then asks the workspace for
more; it reopens and returns again, and that second outcome wakes Personal
too, although Personal's turn had ended. A workspace that delivers a result
and keeps waiting has no outcome, and its delivered result wakes Personal
with a notice naming it. A non-Personal parent that returned
before its child settled again stays settled; that rule is covered by
`test_a_resettled_child_wakes_its_waiting_parent.py`.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import (
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationOutcome
from perdura.kernel.context.result_delivered import (
    CONTEXT_RESULT_DELIVERED,
    ContextResultDelivered,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.operation.handle_ready import HANDLE_READY, decode_handle_ready
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_GOAL = "Build the tiny tracker app."

_HAND_OFF = execute_python_turn(
    "Hand the app to a workspace.",
    f"ws = await workspace.open({_GOAL!r})\nreturn",
)
_WORKSPACE_RETURNS = execute_python_turn("The app is built.", "return")
_PERSONAL_READS = execute_python_turn(
    "The workspace returned; read it.", "outcome = await ws.result()\nreturn"
)
_ENDED = (RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED, RunPhase.WAITING)


async def _workspace_id(host: LaneHost, personal_id: str) -> str:
    """The one workspace Personal opened, once it exists."""

    state = host_server_state(host.app)

    def opened() -> list[str]:
        return [
            str(entry.intent.context_id)
            for entry in state.services.runtime.state.contexts.entries
            if entry.intent.parent_context_id == ContextId(personal_id)
        ]

    await wait_for_context_state(
        state,
        context_id=personal_id,
        predicate=lambda current: bool(opened()),
        what="Personal opening a workspace",
    )
    (workspace_id,) = opened()
    return workspace_id


def _outcome_readiness(state: ContextState) -> list[tuple[str, bool, bool]]:
    """Each workspace.open readiness: its status, whether it woke a Run, read."""

    rows = []
    for frame in state.inbox.frames_named(HANDLE_READY):
        ready = decode_handle_ready(frame.payload, schema_version=frame.schema_version)
        if ready.operation != "workspace.open":
            continue
        deliveries = state.inbox.deliveries_of_message(frame.message_id)
        rows.append(
            (
                ready.status.value,
                any(
                    run.invocation.wake_message_id == frame.message_id
                    for run in state.runs
                ),
                any(
                    item.phase is RunInboxDeliveryPhase.CONSUMED for item in deliveries
                ),
            )
        )
    return rows


async def test_a_reopened_workspace_second_return_wakes_personal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    turns = (
        _HAND_OFF,
        _WORKSPACE_RETURNS,
        _PERSONAL_READS,
        _WORKSPACE_RETURNS,
        _PERSONAL_READS,
    )
    async with scripted_inference(root, monkeypatch, turns) as inference:
        async with open_lane_host(root) as host:
            state = host_server_state(host.app)
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "Build me a tracker app.")
            workspace_id = await _workspace_id(host, personal_id)
            await wait_for_context_state(
                state,
                context_id=personal_id,
                predicate=lambda current: len(current.runs) == 2
                and current.runs[-1].phase in _ENDED
                and inference.unserved_turns == 2,
                what="Personal reading the workspace's first outcome",
            )
            await post_directed_message(host, workspace_id, "Now add a chart.")
            personal = await wait_for_context_state(
                state,
                context_id=personal_id,
                predicate=lambda current: inference.unserved_turns == 0
                and len(current.runs) == 3
                and current.runs[-1].phase in _ENDED,
                what="Personal woken by the reopened workspace's second return",
            )
            workspace = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=lambda current: current.record.goal_outcome is not None,
                what="the workspace's second outcome",
            )

    assert len(workspace.runs) == 2
    assert _outcome_readiness(personal) == [
        (OperationOutcome.SUCCEEDED.value, True, True),
        (OperationOutcome.SUCCEEDED.value, True, True),
    ]
    assert all(run.phase is RunPhase.SUCCEEDED for run in personal.runs)


_DELIVERS_AND_WAITS = execute_python_turn(
    "Deliver the app and wait for the person.",
    """from pathlib import Path
app = await work.create(
    "Build the tracker app",
    refs=[me.context],
    done_when="The app file is ready.",
)
await app.start()
path = Path(me.workspace) / "tracker.html"
path.write_text("<h1>Tracker</h1>")
await app.complete(title="Tracker app", files=[path])
await suspend()""",
)
_PERSONAL_FETCHES = execute_python_turn(
    "The workspace delivered the app; fetch it.",
    """(row,) = await ws.deliveries()
fetched = await ws.fetch(row)
return""",
)


async def test_a_workspace_that_delivers_and_keeps_waiting_reaches_personal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    turns = (_HAND_OFF, _DELIVERS_AND_WAITS, _PERSONAL_FETCHES)
    async with scripted_inference(root, monkeypatch, turns) as inference:
        async with open_lane_host(root) as host:
            state = host_server_state(host.app)
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "Build me a tracker app.")
            workspace_id = await _workspace_id(host, personal_id)
            personal = await wait_for_context_state(
                state,
                context_id=personal_id,
                predicate=lambda current: inference.unserved_turns == 0
                and len(current.runs) == 2
                and current.runs[-1].phase in _ENDED,
                what="Personal woken by the workspace's delivered result",
            )
            workspace = await wait_for_context_state(
                state,
                context_id=workspace_id,
                predicate=lambda current: current.runs[-1].phase is RunPhase.WAITING,
                what="the workspace waiting after its delivery",
            )

    assert workspace.record.goal_outcome is None
    (notice,) = personal.inbox.frames_named(CONTEXT_RESULT_DELIVERED)
    delivered = ContextResultDelivered.model_validate(notice.payload)
    assert str(delivered.context_id) == workspace_id
    assert [item.name for item in delivered.files] == ["tracker.html"]
    assert personal.runs[-1].invocation.wake_message_id == notice.message_id
    assert any(
        item.phase is RunInboxDeliveryPhase.CONSUMED
        for item in personal.inbox.deliveries_of_message(notice.message_id)
    )
    assert personal.runs[-1].phase is RunPhase.SUCCEEDED
    assert _outcome_readiness(personal) == []
