"""Native code sets up an IM account that a person completes.

Code starts a Feishu QR setup, reads the challenge and ends; the setup keeps
waiting for the person to scan. Only the Feishu registration and transport are
doubles. A later CodeRun reads how the setup ended.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.im_activation import install_feishu_doubles
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.run.models import SETTLED_RUN_PHASES

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.gateway")]

_BEGIN = """setup = comms.feishu.setup.begin(name="work", scope="context")
challenge = await setup
settled = setup.settle()
[challenge["status"], bool(challenge["artifacts"].get("qr_content"))]"""

_READ = """ended = await settled
profiles = [profile.name for profile in await comms.list_configured()]
[ended["status"], profiles]"""


@pytest.fixture(autouse=True)
def native_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")


async def _values(host: LaneHost, context: str, count: int) -> list[str | None]:
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda current: len(current.code_runs.settled) >= count
        and all(run.phase in SETTLED_RUN_PHASES for run in current.runs),
        what=f"{count} CodeRuns to end",
    )
    for ended in state.code_runs.settled:
        assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
    return [ended.value_excerpt for ended in state.code_runs.settled]


async def test_a_setup_code_starts_ends_when_the_person_scans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scanned = threading.Event()
    install_feishu_doubles(monkeypatch, scanned)
    script = (
        code_tool_turn("Start the Feishu setup.", _BEGIN),
        "Scan the code with Feishu.",
        code_tool_turn("Read how the setup ended.", _READ),
        "Feishu is connected.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Connect my Feishu")
            scanned.set()
            await converse(host, context, "Scanned")
            values = await _values(host, context, 2)
    assert values[0] == "['waiting_for_scan', True]", values
    assert values[1] == "['completed', ['work']]", values
