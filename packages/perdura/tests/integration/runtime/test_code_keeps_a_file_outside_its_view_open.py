"""A file code opens outside its view stays open for its process, then closes.

Writing outside the sandbox goes through the Host, which holds the file. A real
Host keeps it open across the CodeRuns of the one process, so later code
writes on with the same object, and closes it when that process ends.
"""

from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory

import psutil
import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.run.models import SETTLED_RUN_PHASES

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


@pytest.fixture
def outside() -> Iterator[Path]:
    """A folder outside every root the sandbox lets code write."""

    with TemporaryDirectory(prefix="perdura-outside-", dir="/var/tmp") as root:
        yield Path(root).resolve()


def _held_by_the_host(path: Path) -> bool:
    return any(Path(item.path) == path for item in psutil.Process().open_files())


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The programs quote one fixture path; the rest is fixed text.",
)
def _programs(log: Path) -> dict[str, str]:
    return {
        "open-the-log": f"import os\nfirst_pid = os.getpid()\nlog = open({str(log)!r}, 'w')\nlog.write('one ')",
        "write-on": "log.write('two')\nlog.flush()\nos.getpid() == first_pid",
        "after-the-change": "os.getpid() == first_pid",
    }


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The programs quote one fixture path; the rest is fixed text.",
)
async def test_a_file_outside_the_view_outlives_its_code_but_not_its_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outside: Path
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    log = outside / "log.txt"
    with QueuedInferenceServer(["Done."] * 8) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        for marker, code in _programs(log).items():
            inference.answer_when(marker, execute_python_turn("Run it.", code))
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            granted = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={
                    "execution": {
                        "always_allow": [
                            {
                                "kind": "write-outside",
                                "target": str(outside),
                                "extent": "containing",
                            }
                        ]
                    }
                },
                headers=headers("grant-the-folder", "grant-the-folder"),
            )
            assert granted.status_code == 200, granted.text

            async def settled(marker: str, count: int) -> CodeRunSettlement:
                await post_directed_message(host, context, marker)
                state = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context,
                    predicate=lambda current: len(current.code_runs.settled) >= count
                    and all(run.phase in SETTLED_RUN_PHASES for run in current.runs),
                    what=f"the code of {marker}",
                )
                ended = state.code_runs.settled[count - 1]
                assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
                return ended

            await settled("open-the-log", 1)
            assert _held_by_the_host(log)
            written = await settled("write-on", 2)
            assert written.value_excerpt == "True"
            assert log.read_text() == "one two"
            assert _held_by_the_host(log)

            # A new time zone gives the next code a new process.
            changed = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={"profile": {"user_timezone": "Asia/Tokyo"}},
                headers=headers("new-time-zone", "new-time-zone"),
            )
            assert changed.status_code == 200, changed.text
            replaced = await settled("after-the-change", 3)
            assert replaced.value_excerpt == "False"
            assert not _held_by_the_host(log)
