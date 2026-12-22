"""Any Agent reopens an Agent below its own, and nothing outside it.

Through a real Host and scripted Agents: a workspace the person created starts
a helper Agent with unfinished work and reaches reopen on it, which reads the
open helper unchanged. The same workspace is refused reopening Personal, which
is not below it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.phase_inference import DONE, PhaseInferenceServer, start_phase_models
from helpers.queued_inference import ProviderRequest, ScriptedTurn, code_tool_turn
from perdura.abi.context import ContextLifecycle
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkPhase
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
_START_HELPER = code_tool_turn(
    "Start a helper.",
    "import json\n"
    "helper = await agents.create('Reconcile the ledger (R6-ledger-' + 'helper).')\n"
    '(me.agentdir / "helper.json").write_text(json.dumps(str(helper.context_id)))\n',
)
_HELPER_PARKS = code_tool_turn(
    "Keep the ledger reconciliation open.",
    "pending = await work.create('Reconcile the ledger', done_when='Reconciliation reviewed')\n"
    "await pending.start()",
)


class _NativePhaseInference(PhaseInferenceServer):
    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        answer = super()._answer_outside_the_script(request)
        return "Ready for another request." if answer is DONE else answer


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
    observed = await _until(
        host,
        context_id,
        lambda state: path.exists()
        or any(
            code.outcome is not CodeRunOutcome.SUCCEEDED
            for code in state.code_runs.settled
        ),
        f"the {name} report or a failed CodeRun",
    )
    assert path.exists(), [code.traceback for code in observed.code_runs.settled]
    return _report(host, context_id, name)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only already-created Context identifiers are quoted into these programs.",
)
def _reopen_program(helper_id: str, personal_id: str) -> str:
    return (
        "import json\n"
        "from perdura.abi.tool.agent_handle import AgentHandle\n"
        f"helper = me.get({helper_id!r})\n"
        "outcomes = {'reopened': (await helper.reopen())['lifecycle']}\n"
        "try:\n"
        f"    personal = AgentHandle(context_id={personal_id!r})\n"
        "    await personal.reopen()\n"
        "    outcomes['personal'] = 'done'\n"
        "except OperationFailed as error:\n"
        "    outcomes['personal'] = str(error)\n"
        '(me.agentdir / "reopen.json").write_text(json.dumps(outcomes))\n'
    )


@pytest.mark.anyio
async def test_a_workspace_reopens_its_helper_but_not_personal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "instance"
    parent_phases: dict[str, object] = {_PARENT: _START_HELPER}
    server = _NativePhaseInference(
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
            await _until(
                host,
                parent_id,
                lambda state: bool(state.code_runs.notes)
                and not state.code_runs.pending,
                "the opening inference to conclude",
            )

            working = await _until(
                host,
                helper_id,
                lambda state: bool(state.code_runs.settled),
                "the helper to start its unfinished work",
            )
            (started,) = working.code_runs.settled
            assert started.outcome is CodeRunOutcome.SUCCEEDED, started.traceback
            assert [item.phase for item in working.work.items] == [WorkPhase.ACTIVE]

            parent_phases["PHASE-REOPEN"] = code_tool_turn(
                "Reopen the helper.", _reopen_program(helper_id, personal_id)
            )
            await post_directed_message(host, parent_id, "PHASE-REOPEN")
            outcomes = await _until_reported(host, parent_id, "reopen")
            assert isinstance(outcomes, dict), outcomes
            assert outcomes["reopened"] == "open"
            refusal = outcomes["personal"]
            assert isinstance(refusal, str)
            assert "explicit matching control grant" in refusal, outcomes
            await _until(
                host,
                helper_id,
                lambda state: state.record.lifecycle is ContextLifecycle.OPEN,
                "the helper stays open",
            )
