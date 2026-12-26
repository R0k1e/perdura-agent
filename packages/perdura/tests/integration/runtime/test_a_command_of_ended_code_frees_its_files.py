"""A command approved after its code ended holds its directory only while it needs it."""

from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from helpers.context_view import view_context
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Person
from helpers.queued_inference import configure_local_provider
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.runtime.execution.host_execution_file_admission import (
    HostExecutionFileAdmission,
)
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import IdempotencyKey, PublicContextControlRequest
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

# A command whose code has ended is prepared after the answer, so a directory
# that went during the wait is missed then; one that goes later is missed by the
# one check before the launch.
_NEVER_CHECKED = frozenset({"gone", "denied", "withdrawn"})
_RAN = frozenset({"succeeded", "cancelled"})


@pytest.fixture
def host_files() -> Iterator[Path]:
    # Host files must not live in the Task's private IPC or /tmp views.
    with tempfile.TemporaryDirectory(
        prefix="perdura-ended-code-", dir="/var/tmp"
    ) as directory:
        yield Path(directory).resolve()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="mktemp creates one empty file in the test's own folder; nothing is installed.",
)
def _stop_waiting_for_the_person(folder: Path) -> str:
    """Ask for one command and wait for it no longer than it takes to ask.

    The asking belongs to the program, which runs on beside the model until the
    card is answered.
    """

    return (
        "import asyncio\n"
        "try:\n"
        "    async with asyncio.timeout(0):\n"
        '        await shell.external(["/usr/bin/mktemp", "ran.XXXXXX"],'
        f' justification="Leave a mark.", cwd={str(folder)!r})\n'
        "except TimeoutError:\n"
        "    pass"
    )


def _times_held(directory: os.stat_result) -> int:
    """How often this process holds the directory open."""

    held = 0
    for name in os.listdir("/dev/fd"):
        try:
            found = os.fstat(int(name))
        except OSError:
            continue
        held += stat.S_ISDIR(found.st_mode) and os.path.samestat(found, directory)
    return held


@pytest.mark.parametrize(
    "ending",
    [
        "succeeded",
        "refused",
        "gone",
        "launch_gone",
        "cancelled",
        "stopped",
        "denied",
        "withdrawn",
    ],
)
async def test_the_directory_is_let_go_however_the_command_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_files: Path, ending: str
) -> None:
    folder = host_files / "work"
    folder.mkdir()
    found = folder.stat()
    launching, go_on = anyio.Event(), anyio.Event()
    launch = HostExecutionFileAdmission.authorized_execution

    @asynccontextmanager
    async def at_the_launch(self, requirements, **given):
        if given.get("verify"):
            launching.set()
            await go_on.wait()
            if ending == "launch_gone":
                folder.rmdir()
            if ending == "refused":
                raise PermissionError("The command is refused at its start")
        async with launch(self, requirements, **given) as plan:
            yield plan

    async def until_let_go() -> None:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while _times_held(found):
                await anyio.sleep(0.05)

    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(
            "Leave a mark", _stop_waiting_for_the_person(folder), background=True
        )
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.personal()
            await person.write(agent, "Leave a mark")
            [card] = await person.asked(agent)
            await person.rests(agent)
            monkeypatch.setattr(
                HostExecutionFileAdmission, "authorized_execution", at_the_launch
            )
            if ending == "gone":
                folder.rmdir()
            if ending != "withdrawn":
                await person.approve(
                    agent, card, "deny" if ending == "denied" else "approve"
                )
            if ending not in _NEVER_CHECKED:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await launching.wait()
                assert _times_held(found)
            if ending in {"cancelled", "withdrawn"}:
                state = await view_context(
                    host_server_state(host.app).services.runtime, agent
                )
                cancelled = await host.sdk.contexts.cancel(
                    SdkContextId(agent),
                    PublicContextControlRequest(
                        expected_revision=state.record.control_revision
                    ),
                    idempotency_key=IdempotencyKey("cancel-this-agent"),
                )
                assert isinstance(cancelled, Success), cancelled
            if ending != "stopped":
                go_on.set()

                async def ended() -> list[object] | None:
                    outcomes = [
                        call[1]
                        for run in await person.code_runs(agent)
                        for call in run["calls"]
                        if call[0] == "shell.external"
                    ]
                    return outcomes if all(outcomes) else None

                outcomes = await person.until(ended, "the command to end")
                # Cancelling the work leaves a command that was started alone.
                assert (set(outcomes) == {"succeeded"}) is (ending in _RAN)
                await until_let_go()
        await until_let_go()
    assert launching.is_set() is (ending not in _NEVER_CHECKED)
    assert len(list(host_files.glob("work/ran.*"))) == (ending in _RAN)
