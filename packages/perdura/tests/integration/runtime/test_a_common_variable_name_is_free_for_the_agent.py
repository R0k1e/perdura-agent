"""An Agent's own variables may be named `im`, `info` and `memory`.

Scenario: AGENT-NAMES-001. An inference's first CodeRun binds the three names
the way ordinary Python does (`im = Image.open(...)`, `info = {}`,
`memory = []`); the runtime no longer owns them. Its second CodeRun reaches the
renamed surfaces: `comms`, `man(...)` and `wiki.search(...)`.
"""

from __future__ import annotations

from ast import literal_eval
from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.namespace")]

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
}
report""",
)

_DONE = "The common names and the renamed surfaces were checked."


async def test_common_variable_names_are_free_and_the_renamed_surfaces_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    turns = (_BIND_COMMON_VARIABLES, _REACH_THE_RENAMED_SURFACES, _DONE)
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            created = await host.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": (
                        "Bind common variable names, then use comms, man and wiki."
                    ),
                    "spec": {"model_id": SCRIPTED_MODEL_ID, "mcp_servers": []},
                },
                headers=headers("agent-common-names", "agent-common-names"),
            )
            assert created.status_code == 200, created.text
            context_id = str(created.json()["context_id"])
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: any(
                    note.text == _DONE for note in snapshot.code_runs.notes
                ),
                what="the inference to check the common names and surfaces",
            )

    settled = state.code_runs.settled
    assert len(settled) == 2, [
        (code_run.outcome, code_run.traceback) for code_run in settled
    ]
    for code_run in settled:
        assert code_run.outcome is CodeRunOutcome.SUCCEEDED, code_run.traceback
    report = settled[-1].value_excerpt
    assert report is not None
    assert literal_eval(report) == {
        "variables": ["an image", {"kind": "mapping"}, ["state"]],
        "comms_lists_profiles": True,
        "man_page_is_text": True,
        "wiki_hits": 0,
    }
