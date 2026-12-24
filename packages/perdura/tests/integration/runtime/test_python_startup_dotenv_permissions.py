"""A workspace dotenv does not stop Python startup."""

from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.execution")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The queued program only writes a literal marker beneath its actual workspace and then returns; dotenv contents are fixed fixture data, not a process or dependency acquisition script.",
)
async def test_a_workspace_dotenv_does_not_stop_python_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    store = tmp_path / "instance"
    folder = tmp_path / "workspace"
    folder.mkdir()
    dotenv = folder / ".env"
    dotenv.write_text("STARTUP_VALUE=ordinary\n", encoding="utf-8")
    marker = folder / "python-started.marker"
    programs = (
        execute_python_turn(
            "Record that Python startup completed.",
            '(me.workspace / "python-started.marker").write_text("started")',
        ),
        execute_python_turn("Finish the startup probe.", return_expression()),
    )
    async with scripted_inference(store, monkeypatch, programs) as inference:
        async with open_lane_host(store) as host:
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={
                    "name": "Startup with a dotenv",
                    "instructions": "Run the startup probe",
                    "folder": str(folder),
                },
                headers=headers("dotenv-startup-context", "dotenv-startup-context"),
            )
            assert created.status_code == 200, created.text
            owner = ContextId(created.json()["context_id"])
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(owner),
                predicate=lambda state: bool(inference_read_facts(state))
                and all(
                    fact.phase in SETTLED_RUN_PHASES
                    for fact in inference_read_facts(state)
                ),
                what="the workspace startup to finish",
            )
            state = host_server_state(host.app).services.runtime.resident_state(owner)
            facts = inference_read_facts(state)
            assert facts
            assert all(fact.error is None for fact in facts), facts
            assert marker.read_text(encoding="utf-8") == "started"
            assert inference.request_count >= 1
