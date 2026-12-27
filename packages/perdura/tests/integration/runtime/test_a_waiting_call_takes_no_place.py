"""Ended code whose call waits for a person leaves its place to other Agents.

The Host has one place for code. The first Agent's code has ended and its card
is open; the second Agent's code runs, and the approval that comes afterwards
still carries the call out.
"""

from __future__ import annotations

import tempfile
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import yaml
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Person
from helpers.queued_inference import configure_local_provider
from perdura.infra.config.paths import instance_config_path
from perdura.infra.runtime.code_residency_pool import CodeResidencyPool
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_ASK = "Leave a mark"
_OTHER = "Work meanwhile"


@pytest.fixture
def folder() -> Iterator[Path]:
    # Host files must not live in the Task's private IPC or /tmp views.
    with tempfile.TemporaryDirectory(
        prefix="perdura-place-", dir="/var/tmp"
    ) as directory:
        yield Path(directory).resolve()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="mktemp creates one empty file in the test's own folder; nothing is installed.",
)
def _leaves_a_card(folder: Path) -> str:
    return (
        'mark = shell.external(["/usr/bin/mktemp", "ran.XXXXXX"],'
        f' justification="Leave a mark.", cwd={str(folder)!r})\n'
    )


@pytest.mark.parametrize(
    ("resting_bytes", "stays"),
    [(512 * 1024**2, True), (0, False)],
    ids=["its-process-rests", "its-process-ended"],
)
async def test_another_agent_runs_code_and_the_call_is_carried_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    folder: Path,
    resting_bytes: int,
    stays: bool,
) -> None:
    residency = {"max_resident_tasks": 1, "resting_code_max_bytes": resting_bytes}
    tmp_path.mkdir(parents=True, exist_ok=True)
    instance_config_path(tmp_path).write_text(
        yaml.safe_dump({"runtime": {"residency": residency}}), encoding="utf-8"
    )
    ended: list[ContextId] = []
    hold = CodeResidencyPool.hold

    @asynccontextmanager
    async def noted(pool: CodeResidencyPool, owner: ContextId) -> AsyncIterator[None]:
        async with hold(pool, owner):
            yield
        ended.append(owner)

    monkeypatch.setattr(CodeResidencyPool, "hold", noted)
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, _leaves_a_card(folder))
        script.when(_OTHER, "await me.dashboard.send('It ran')")
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            asking = await person.workspace("Asking")
            other = await person.workspace("Other")
            await person.write(asking, _ASK)
            [card] = await person.asked(asking)
            await person.rests(asking)

            await person.write(other, _OTHER)
            await person.told(other, "It ran")
            assert (ContextId(asking) not in ended) is stays
            assert list(folder.iterdir()) == []

            await person.approve(asking, card)

            async def is_told() -> bool | None:
                return "call_settled" in script.asked() or None

            await person.until(is_told, "the Agent to hear of the end")
            await person.rests(asking)
            [run] = await person.code_runs(asking)
            assert [outcome for _name, outcome, _error in run["calls"]] == ["succeeded"]
            assert len(list(folder.iterdir())) == 1
            tellings = [
                payload
                for payload in script.received_payloads
                if "call_settled" in str(payload)
            ]
            assert len(tellings) == 1
