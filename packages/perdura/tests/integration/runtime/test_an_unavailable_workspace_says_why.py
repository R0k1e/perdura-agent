"""A workspace whose owner fails to open says why, and Personal keeps running.

Through a real Host and a scripted Agent: Personal holds a Handle to a
workspace the person created. In the next Host lifetime that workspace's
Plugin definition loading fails, with a record validation error or another
error, so its owner is quarantined while it opens. The Dashboard reads the
typed failure kind in the 503 problem and in the directory, and a Personal
turn that addresses the workspace receives a typed unavailability result and
completes.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from helpers.conversation_runs import (
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import read_test_context_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.infra.plugin.message_definition_package import (
    PinnedPluginMessageDefinitionPublicationLoader,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, InferenceAddress

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_HOLD = execute_python_turn(
    "Keep the notes workspace at hand.",
    "ws = (await workspace.list())[0]\n" + return_expression(),
)
_REACH = execute_python_turn(
    "Check on the notes workspace.",
    """import json
outcomes = {"held": await ws.state()}
try:
    await ws.send("Are the notes current?")
    outcomes["send"] = None
except OperationFailed as failure:
    outcomes["send"] = {
        "code": str(failure.error.code),
        "category": failure.error.category.value,
        "details": failure.error.details,
        "sentence": str(failure),
    }
listed = await workspace.list()
outcomes["listed"] = [[h.context_id, await h.state()] for h in listed]
(me.agentdir / "reach.json").write_text(json.dumps(outcomes))
"""
    + return_expression(),
)


async def _create_workspace(host: LaneHost) -> str:
    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": "Notes"},
        headers=headers("notes-workspace", "notes-workspace"),
    )
    assert created.status_code == 200, created.text
    return str(created.json()["context_id"])


def _refused_records() -> None:
    ContextState.model_validate({"corrupt": True})


def _plugin_fault() -> None:
    raise RuntimeError("injected Plugin definition loading failure")


def _fail_opening(
    monkeypatch: pytest.MonkeyPatch, workspace: str, fault: Callable[[], None]
) -> None:
    """Make the workspace's owner fail while it loads its Plugin definitions."""

    original = PinnedPluginMessageDefinitionPublicationLoader.load_current

    async def load_current(loader, state):
        if isinstance(state, ContextState) and str(state.record.context_id) == (
            workspace
        ):
            fault()
        return await original(loader, state)

    monkeypatch.setattr(
        PinnedPluginMessageDefinitionPublicationLoader, "load_current", load_current
    )


_UNAVAILABLE = (
    "Agent {workspace} is unavailable: its stored records failed validation "
    "when it opened. It stays unavailable until Perdura restarts."
)


def _expected_detail(workspace: str, failure: str) -> dict[str, object]:
    return {
        "context_id": workspace,
        "cause": "owner_failed",
        "failure": failure,
        "plugins": [],
    }


@pytest.mark.parametrize(
    ("fault", "failure"),
    ((_refused_records, "records_invalid"), (_plugin_fault, "plugin_failed")),
)
async def test_a_failed_load_states_its_failure_kind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: Callable[[], None],
    failure: str,
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ()):
        async with open_lane_host(root) as host:
            workspace = await _create_workspace(host)
        _fail_opening(monkeypatch, workspace, fault)
        async with open_lane_host(root) as host:
            for _ in range(2):
                read = await host.http.get(f"/ui-api/v1/contexts/{workspace}")
                assert read.status_code == 503, read.text
                problem = read.json()["detail"]
                assert problem["code"] == "unavailable"
                assert problem["detail"] == _expected_detail(workspace, failure)
            listed = await host.http.get("/ui-api/v1/workspaces")
            assert listed.status_code == 200, listed.text
            (row,) = [
                item
                for item in listed.json()["items"]
                if item["context_id"] == workspace
            ]
            assert row["availability"] == "unavailable"
            assert row["title"] == "Notes"
            assert row["unavailable_cause"] == "owner_failed"
            assert row["unavailable_failure"] == failure


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent scripts retain a workspace Handle, address the unavailable workspace and record typed failure data in a local JSON file; they launch no process or dependency installation.",
)
async def test_personal_keeps_running_past_an_unavailable_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, (_HOLD, _REACH)) as inference:
        async with open_lane_host(root) as host:
            personal = await personal_context_id(host)
            workspace = await _create_workspace(host)
            held_inference = await converse(
                host, personal, "Keep the notes workspace at hand."
            )
            held = await host.read(read_test_context_state, ContextId(personal))
            (code,) = held.code_runs.records_of(InferenceAddress(held_inference))
            settlement = held.code_runs.settlement(code.code_run_id)
            assert (
                settlement is not None
                and settlement.outcome is CodeRunOutcome.SUCCEEDED
            )
            assert held.namespace_head is not None
            assert held.namespace_head.code_run_claim_id == code.claim_id
        _fail_opening(monkeypatch, workspace, _refused_records)
        async with open_lane_host(root) as host:
            inference_id = InferenceAddress(
                await converse(host, personal, "Are the notes current?")
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal,
                predicate=lambda snapshot: any(
                    fact.inference_id == inference_id
                    for fact in inference_read_facts(snapshot)
                ),
                what="the Personal inference that addressed the workspace",
            )
            (fact,) = (
                fact
                for fact in inference_read_facts(state)
                if fact.inference_id == inference_id
            )
            assert fact.phase is RunPhase.SUCCEEDED, fact.error
            (code,) = state.code_runs.records_of(inference_id)
            settlement = state.code_runs.settlement(code.code_run_id)
            assert settlement is not None
            assert settlement.outcome is CodeRunOutcome.SUCCEEDED, (
                settlement.detail,
                settlement.traceback,
            )
            assert inference.unserved_turns == 0
            outcomes = json.loads(
                (
                    context_shared_root(root, ContextId(personal)) / "reach.json"
                ).read_text()
            )
    assert outcomes["send"]["code"] == "context_unavailable"
    stated = outcomes["send"]["details"]
    expected = _expected_detail(workspace, "records_invalid")
    assert {key: stated[key] for key in expected} == expected
    # What is known is stated: the held Handle and the listed one read the
    # cause and the sentence a call through them is refused with.
    known = {
        "reference": "present",
        "availability": "unavailable",
        "unavailable_cause": "owner_failed",
        "unavailable_failure": "records_invalid",
        "unavailable_reason": _UNAVAILABLE.format(workspace=workspace),
    }
    held_state = outcomes["held"]
    assert {key: held_state.get(key) for key in known} == known, held_state
    assert known["unavailable_reason"] in outcomes["send"]["sentence"]
    [[listed_id, listed_state]] = outcomes["listed"]
    assert listed_id == workspace
    assert {key: listed_state.get(key) for key in known} == known, listed_state
    # Personal's Workspace directory keeps the Workspace and says why.
    asked = next(
        text
        for payload in inference.received_payloads
        if "Are the notes current?" in (text := json.dumps(payload))
    )
    assert f'{workspace}  \\"Notes\\"  unavailable' in asked, asked
    assert known["unavailable_reason"] in asked


_DELEGATE = execute_python_turn(
    "Hand the notes summary to the notes workspace.",
    "ws = (await workspace.list())[0]\n"
    "await ws.delegate('Summarize the ' + 'notes')\n" + return_expression(),
)


async def _delegations(host: LaneHost, request: str) -> list[dict[str, object]]:
    listed = await host.http.get(
        "/ui-api/v1/personal/delegations", params={"request_message_id": request}
    )
    assert listed.status_code == 200, listed.text
    return list(listed.json())


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent script delegates a literal task to the workspace it lists; it launches no process or dependency installation.",
)
async def test_a_delegation_to_an_unavailable_workspace_stays_listed_with_its_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, (_DELEGATE,)) as inference:
        inference.answer_when("Summarize the notes", "")
        async with open_lane_host(root) as host:
            personal = await personal_context_id(host)
            workspace = await _create_workspace(host)
            request = await post_directed_message(
                host, personal, "Hand the notes summary to the notes workspace."
            )
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=workspace,
                predicate=lambda snapshot: bool(snapshot.work.items)
                and all(
                    fact.phase in SETTLED_RUN_PHASES
                    for fact in inference_read_facts(snapshot)
                ),
                what="the workspace to receive the delegated WorkItem and settle",
            )
            (readable,) = await _delegations(host, request)
            assert readable["goal"] == "Summarize the notes"
            assert readable["phase"] is not None
            assert readable.get("unavailable") is None
        _fail_opening(monkeypatch, workspace, _refused_records)
        async with open_lane_host(root) as host:
            (kept,) = await _delegations(host, request)
    # Only the workspace knows the phase of a delegation Personal has seen no
    # end for; everything Personal recorded and the cause stay listed.
    assert kept == {
        "request_message_id": request,
        "workspace_id": workspace,
        "work_item_id": readable["work_item_id"],
        "goal": "Summarize the notes",
        "phase": None,
        "unavailable": {
            "context_id": workspace,
            "cause": "owner_failed",
            "failure": "records_invalid",
            "plugins": [],
        },
    }
