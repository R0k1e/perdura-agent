"""An upgraded v0.1.4 namespace keeps readable variables and names every lost one once.

The immutable fixture was produced by a real v0.1.4 Host whose Agent bound ten
ordinary variables alongside Handles and models whose classes are gone on this
build (alone, inside lists, and inside dicts). Opening the upgraded store on
this build restores every ordinary variable, preserves containers around dropped
Handles with ``None`` at the dropped slot, omits variables whose pickled class
is gone rather than failing the whole namespace, and tells the Agent once what
each unreadable name was.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import read_test_context_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.inference_phases import SETTLED_PHASES
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunSettlement
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.namespace")]

_FIXTURE = (
    Path(__file__).parents[2] / "fixtures/persisted/released_namespace_gone_classes_1"
)

_FIRST_READ = execute_python_turn(
    "Read restored ordinary variables and check lost names.",
    """g = globals()
ordinaries = {
    "ord_0": ord_0,
    "ord_1": ord_1,
    "ord_2": ord_2,
    "ord_3": ord_3,
    "ord_4": list(ord_4),
    "ord_5": ord_5,
    "ord_6": ord_6,
    "ord_7": ord_7.decode("ascii"),
    "ord_8": sorted(ord_8),
    "ord_9": ord_9,
}
absent = {
    name: (name in g)
    for name in (
        "h_channel_reply",
        "h_user_channel",
        "h_user_reply",
        "v_code_action",
        "v_msg_action",
        "v_spawn_action",
        "v_goal_status",
        "v_handle_not_ready",
        "list_with_gone_model",
        "dict_with_gone_model",
    )
}
report = {
    "ordinaries": ordinaries,
    "absent": absent,
    "list_with_gone_handle": list_with_gone_handle,
    "dict_with_gone_handle": dict_with_gone_handle,
}
"""
    + written_report_return(),
)

_SECOND_READ = execute_python_turn(
    "Confirm restored ordinary state stays bound and notes are not repeated.",
    'report = {"ord_0": ord_0, "ord_9": ord_9}\n' + written_report_return(),
)


async def _run_ids(host: LaneHost, context_id: str) -> tuple[str, ...]:
    response = await host.http.get(f"/ui-api/v1/contexts/{context_id}/inferences")
    assert response.status_code == 200, response.text
    return tuple(item["inference_id"] for item in response.json()["items"])


async def _follow_up(
    host: LaneHost, context_id: str, text: str
) -> tuple[tuple[CodeRunSettlement, ...], JsonObject]:
    state_before = await host.read(read_test_context_state, ContextId(context_id))
    before_settled = len(state_before.code_run_ends)
    before_infs = frozenset(await _run_ids(host, context_id))
    channel = operator_channel_id(ContextId(context_id))
    posted = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/{channel}/messages",
        json={"message": text},
        headers=headers(text, text),
    )
    assert posted.status_code == 200, posted.text
    settled = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda snapshot: any(
            str(fact.inference_id) not in before_infs and fact.phase in SETTLED_PHASES
            for fact in snapshot.inference_facts
        ),
        what="the follow-up inference to settle",
    )
    later = next(
        fact
        for fact in settled.inference_facts
        if str(fact.inference_id) not in before_infs
    )
    assert later.phase is RunPhase.SUCCEEDED, (
        later.error.developer.summary if later.error is not None else None
    )
    report = await host.read(
        read_written_json_object,
        ContextId(context_id),
        context="upgraded v0.1.4 namespace report",
    )
    return tuple(settled.code_run_ends[before_settled:]), report


async def test_a_released_namespace_with_gone_classes_keeps_ordinary_variables_and_names_lost_ones_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_FIXTURE / "instance", root)
    context_id = str(
        json.loads((_FIXTURE / "identities.json").read_text())["context_id"]
    )

    async with scripted_inference(root, monkeypatch, (_FIRST_READ, _SECOND_READ)):
        async with open_lane_host(root) as host:
            first_runs, first_report = await _follow_up(
                host, context_id, "Read the restored variables."
            )
            assert first_report["ordinaries"] == {
                "ord_0": 0,
                "ord_1": "one",
                "ord_2": [2, 3],
                "ord_3": {"k": "v"},
                "ord_4": [4, 5],
                "ord_5": 5.5,
                "ord_6": True,
                "ord_7": "seven",
                "ord_8": [8, 9],
                "ord_9": "nine",
            }
            assert first_report["absent"] == {
                "h_channel_reply": False,
                "h_user_channel": False,
                "h_user_reply": False,
                "v_code_action": False,
                "v_msg_action": False,
                "v_spawn_action": False,
                "v_goal_status": False,
                "v_handle_not_ready": False,
                "list_with_gone_model": False,
                "dict_with_gone_model": False,
            }
            # Dropped nested Handles become None in place; surrounding entries stay.
            assert first_report["list_with_gone_handle"] == [
                "before_h",
                None,
                "after_h",
            ]
            assert first_report["dict_with_gone_handle"] == {
                "keep": 1,
                "gone": None,
                "also_keep": "ok",
            }

            assert first_runs, "expected a settled CodeRun on the restored namespace"
            notes = first_runs[0].context_notes
            expected_named_losses = (
                ("h_channel_reply", "ChannelReplyHandle"),
                ("h_user_channel", "UserChannelHandle"),
                ("h_user_reply", "UserChannelReplyHandle"),
                ("list_with_gone_handle[1]", "UserChannelHandle"),
                ("dict_with_gone_handle['gone']", "UserChannelReplyHandle"),
                ("v_code_action", "CodeActionSpec"),
                ("v_msg_action", "MsgActionSpec"),
                ("v_spawn_action", "SpawnActionSpec"),
                ("v_goal_status", "ContextGoalStatus"),
                ("v_handle_not_ready", "HandleNotReady"),
                ("list_with_gone_model", "list"),
                ("dict_with_gone_model", "dict"),
            )
            for name, kind in expected_named_losses:
                matching = [note for note in notes if name in note and kind in note]
                assert len(matching) == 1, (
                    f"expected exactly one restore note for {name} ({kind}); notes={notes!r}"
                )
            for i in range(10):
                assert not any(f"ord_{i}" in note for note in notes), notes

            second_runs, second_report = await _follow_up(
                host, context_id, "Confirm ordinary variables stay bound."
            )
            assert second_report == {"ord_0": 0, "ord_9": "nine"}
            assert second_runs and second_runs[0].context_notes == ()
