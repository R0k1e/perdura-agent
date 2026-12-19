"""Any Agent reopens an Agent below its own, and nothing outside it.

Through a real Host and scripted Agents: a workspace the person created starts
a helper Agent and reaches reopen on it, which reads the open helper unchanged.
The same workspace is refused reopening Personal, which is not below it.
"""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.phase_inference import PhaseInferenceServer, start_phase_models
from helpers.queued_inference import execute_python_turn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_PARENT = "R6-ledger-parent"
# Joined only when the parent's code runs, so the parent's own requests never
# carry the helper's marker.
_HELPER = "R6-ledger-helper"
_START_HELPER = execute_python_turn(
    "Start a helper.",
    "import json\n"
    "helper = await agents.create('Reconcile the ledger (R6-ledger-' + 'helper).')\n"
    '(me.agentdir / "helper.json").write_text(json.dumps(str(helper.context_id)))\n'
    "await suspend()",
)
_HELPER_PARKS = execute_python_turn("Waiting.", "await suspend()")


def _report(host: LaneHost, context_id: str, name: str) -> object:
    return json.loads(
        (
            context_shared_root(host.store_root, ContextId(context_id)) / f"{name}.json"
        ).read_text()
    )


async def _until(host: LaneHost, context_id: str, predicate, what: str) -> ContextState:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=predicate,
        what=what,
    )


async def _until_reported(host: LaneHost, context_id: str, name: str) -> object:
    path = context_shared_root(host.store_root, ContextId(context_id)) / f"{name}.json"
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not path.exists():
            await anyio.sleep(0.05)
    return _report(host, context_id, name)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only already-created Context identifiers are quoted into these programs.",
)
def _reopen_program(helper_id: str, personal_id: str) -> str:
    return (
        "import json\n"
        f"helper = type(me.context)(context_id={helper_id!r})\n"
        f"personal = type(me.context)(context_id={personal_id!r})\n"
        "outcomes = {'reopened': (await helper.reopen())['lifecycle']}\n"
        "try:\n"
        "    await personal.reopen()\n"
        "    outcomes['personal'] = 'done'\n"
        "except Exception as error:\n"
        "    outcomes['personal'] = str(error)\n"
        '(me.agentdir / "reopen.json").write_text(json.dumps(outcomes))\n'
        "await suspend()"
    )


@pytest.mark.anyio
async def test_a_workspace_reopens_its_helper_but_not_personal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    parent_phases: dict[str, object] = {_PARENT: _START_HELPER}
    server = PhaseInferenceServer(
        {
            _PARENT: parent_phases,
            _HELPER: {_HELPER: _HELPER_PARKS},
        }
    )
    with server:
        await start_phase_models(store_root, server, monkeypatch)
        async with open_lane_host(store_root) as host:
            personal_id = await personal_context_id(host)
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"instructions": f"Keep the ledger ({_PARENT})."},
                headers=headers("ledger-workspace", "ledger-workspace"),
            )
            assert created.status_code == 200, created.text
            parent_id = str(created.json()["context_id"])
            helper_id = await _until_reported(host, parent_id, "helper")
            assert isinstance(helper_id, str)

            parent_phases["PHASE-REOPEN"] = execute_python_turn(
                "Reopen the helper.", _reopen_program(helper_id, personal_id)
            )
            await post_directed_message(host, parent_id, "PHASE-REOPEN")
            outcomes = await _until_reported(host, parent_id, "reopen")
            assert isinstance(outcomes, dict), outcomes
            assert outcomes["reopened"] == "open"
            assert outcomes["personal"] != "done", outcomes
            await _until(
                host,
                helper_id,
                lambda state: state.record.lifecycle is ContextLifecycle.OPEN,
                "the helper stays open",
            )
