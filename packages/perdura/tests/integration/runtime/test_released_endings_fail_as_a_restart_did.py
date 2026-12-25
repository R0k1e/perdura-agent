"""An upgraded store shows as failed only the work a v0.1.4 restart failed.

Each v0.1.4 capture is upgraded and opened with a model that ends any work.
The upgrade ends a released Run itself only where a plain restart of v0.1.4
failed it too, with the same sentence: a Run with no restart left
(`killed_last`) and an idle Maintenance round (`idle_maintenance`). Work
v0.1.4 took up again goes on, and a pause or a cancel stays one. So each
Context page counts the failures v0.1.4 counted after its restart.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import scripted_inference

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.storage")]

_RELEASED = Path(__file__).parents[2] / "fixtures/persisted/released_step_work_1"
# Failed work per store after a plain v0.1.4 restart, measured on v0.1.4.
_FAILED = {
    "killed_last": 1,
    "idle_maintenance": 1,
    "killed_cancel": 0,
    "killed_pause": 0,
    "killed_effect": 0,
    "killed_python": 0,
    "goal_revised": 0,
    "awaiting_approval": 0,
    "model_never_answered": 0,
    "stopped_between_steps": 0,
}


def _context_ids(scenario: str) -> list[str]:
    identities = json.loads((_RELEASED / scenario / "identities.json").read_text())
    found: list[str] = []
    for value in identities.values():
        found.extend(value if isinstance(value, list) else [value])
    return [str(item) for item in found]


@pytest.mark.parametrize(("scenario", "failed"), sorted(_FAILED.items()))
async def test_the_page_counts_the_failures_a_restart_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, failed: int
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / scenario / "instance", root)
    counted = 0
    async with scripted_inference(root, monkeypatch, ["Done."] * 8):
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            for context_id in _context_ids(scenario):
                await wait_for_context_state(
                    server,
                    context_id=context_id,
                    predicate=lambda state: parked(state) or state.record.paused,
                    what=f"{scenario}: the upgraded Context to settle",
                )
                page = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/observability"
                )
                assert page.status_code == 200, page.text
                counted += page.json()["failed_inference_count"]
    assert counted == failed
