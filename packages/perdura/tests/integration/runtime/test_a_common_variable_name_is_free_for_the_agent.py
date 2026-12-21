"""An Agent's own variables may be named `im`, `info` and `memory`.

Scenario: AGENT-NAMES-001. A Run's first Step binds the three names the way
ordinary Python does (`im = Image.open(...)`, `info = {}`, `memory = []`); the
runtime no longer owns them. Its second Step reaches the renamed surfaces:
`comms`, `man(...)` and `wiki.search(...)`.
"""

from __future__ import annotations

import pytest
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    NamingAnswer,
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
)
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    json_object,
)
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome

_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()

pytestmark = pytest.mark.contract_family("runtime.namespace")

_BIND_COMMON_VARIABLES = execute_python_turn(
    "Binding the names an Agent's own code uses.",
    """im = "an image"
info = {"kind": "mapping"}
memory = ["state"]""",
)

_REACH_THE_RENAMED_SURFACES = execute_python_turn(
    "Reaching comms, man and wiki.",
    """page = await man("web")
hits = await wiki.search("nothing stored yet", context=me.get(me.context_id))
report = {
    "variables": [im, info, memory],
    "comms_lists_profiles": callable(comms.list_configured),
    "man_page_is_text": isinstance(str(page), str) and len(str(page)) > 0,
    "wiki_hits": len(hits),
}""",
)

_RETURN_THE_REPORT = execute_python_turn(
    "Returning the report.",
    return_expression("report"),
)


@pytest.mark.asyncio(loop_scope="session")
async def test_common_variable_names_are_free_and_the_renamed_surfaces_work(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load(
        (
            _BIND_COMMON_VARIABLES,
            _REACH_THE_RENAMED_SURFACES,
            _RETURN_THE_REPORT,
        )
    )
    lane_inference.naming_answers.append(NamingAnswer(run_name="common variable names"))
    run = await execute_agent_program(
        host.sdk,
        "bind common variable names then use comms, man and wiki",
        permissions=_OWNED_CONTEXT_PERMISSIONS,
    )

    settled = run.state.code_runs.settled
    assert len(settled) == 3, {
        "turns": [
            (turn.turn, turn.finish_reason, turn.code_run_id)
            for turn in run.state.code_runs.turns
        ],
        "code_runs": [(code_run.outcome, code_run.traceback) for code_run in settled],
        "refused_observations": lane_inference.refused_observations,
    }
    assert all(code_run.outcome is CodeRunOutcome.SUCCEEDED for code_run in settled), [
        {
            "code_runs": [
                (code_run.outcome, code_run.traceback) for code_run in settled
            ],
            "turns": [
                (turn.turn, turn.finish_reason, turn.code_run_id)
                for turn in run.state.code_runs.turns
            ],
            "refused_observations": lane_inference.refused_observations,
        }
    ]
    report = json_object(run.output, context="agent names run output")
    assert report == {
        "variables": ["an image", {"kind": "mapping"}, ["state"]],
        "comms_lists_profiles": True,
        "man_page_is_text": True,
        "wiki_hits": 0,
    }
