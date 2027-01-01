"""A person pauses an Agent that tidies its context, and lets it go on.

A Maintenance answers nobody: what started it is the end of an earlier turn, or
the work that filled the context. It goes on as a Maintenance, and the work that
filled the context goes on after it.
"""

from __future__ import annotations

import json
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
import yaml
from helpers.http_sdk_lane_app import open_lane_host
from helpers.idle_maintenance import one_step_window
from helpers.person_at_the_host import AgentScript, Json, Person
from helpers.queued_inference import (
    ProviderRefusal,
    ScriptedTurn,
    configure_local_provider,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.config.paths import instance_config_path

pytestmark = pytest.mark.anyio

_WORK = "Write it down"
_LATER = "Are you there"


def _refusal(code: str) -> ProviderRefusal:
    return ProviderRefusal(
        status=400,
        body={
            "error": {
                "message": "The provider refused this request",
                "type": "invalid_request_error",
                "code": code,
            }
        },
    )


class _Upkeep(AgentScript):
    """A model that is asked for Maintenance, and holds its first answer to it."""

    def __init__(self, *, full: bool) -> None:
        super().__init__()
        self.maintenances = 0
        self.refuses: ProviderRefusal | None = None
        self.asked_for_it = threading.Event()
        self.answers = threading.Event()
        self._full = full

    def answer(self, payload: object) -> ScriptedTurn:
        if "This inference is Maintenance" in json.dumps(payload):
            self.maintenances += 1
            self.asked_for_it.set()
            self.answers.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
            return self.refuses or "Maintained."
        if self._full:
            self._full = False
            return _refusal("context_length_exceeded")
        return super().answer(payload)


@pytest.fixture(params=["idle", "urgent"])
def upkeep(request: pytest.FixtureRequest) -> Iterator[_Upkeep]:
    script = _Upkeep(full=request.param == "urgent")
    with script:
        try:
            yield script
        finally:
            script.answers.set()


@asynccontextmanager
async def _in_maintenance(
    root: Path, monkeypatch: pytest.MonkeyPatch, script: _Upkeep
) -> AsyncIterator[tuple[Person, str]]:
    """An Agent whose model was asked for Maintenance and has not answered."""

    root.mkdir(parents=True, exist_ok=True)
    instance_config_path(root).write_text(
        yaml.safe_dump(
            {
                "runtime": {
                    "execution": {
                        "maintenance_idle_seconds": 0.1,
                        "maintenance_idle_min_tail_chars": 1,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    await configure_local_provider(root, script.port, monkeypatch)
    script.when(_WORK, "await me.dashboard.send('Written')")
    script.when(_LATER, "await me.dashboard.send('Here')")
    async with open_lane_host(root) as host:
        person = Person(host)
        agent = await person.workspace("Notes")
        await one_step_window(host)
        await person.write(agent, _WORK)
        assert await anyio.to_thread.run_sync(
            script.asked_for_it.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        yield person, agent


async def _control(person: Person, agent: str, action: str) -> None:
    state = await person.view(f"/ui-api/v1/contexts/{agent}/state")
    await person.change(
        "POST",
        f"/ui-api/v1/contexts/{agent}:{action}",
        {"expected_revision": state["control_revision"]},
    )


async def _inferences(person: Person, agent: str) -> list[tuple[str, object]]:
    """Its Inferences as the person sees them: the phase, and why one failed."""

    page = await person.view(f"/ui-api/v1/contexts/{agent}/inferences")
    rows = page["items"]
    assert isinstance(rows, list), rows
    return [(str(row["phase"]), row["failure"]) for row in rows]


async def _phases(person: Person, agent: str) -> list[str]:
    return [phase for phase, _ in await _inferences(person, agent)]


async def _none_failed(person: Person, agent: str) -> None:
    rows = await _inferences(person, agent)
    assert [failure for phase, failure in rows if phase == "failed"] == []


async def _rests(person: Person, agent: str, *expected: str) -> None:
    """Wait until its Inferences ended, one of each phase named here among them."""

    async def ended() -> list[str] | None:
        phases = await _phases(person, agent)
        return phases if {"paused", "succeeded", "failed"}.issuperset(phases) else None

    phases = await person.until(ended, "every Inference to end")
    assert sorted(phases) == sorted(expected)


@pytest.mark.parametrize("restarted", [False, True], ids=["same-host", "restarted"])
async def test_it_goes_on_when_the_person_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upkeep: _Upkeep, restarted: bool
) -> None:
    async with _in_maintenance(tmp_path, monkeypatch, upkeep) as (person, agent):
        await _control(person, agent, "pause")
        upkeep.answers.set()
        if not restarted:
            await _resumes(person, upkeep, agent)
    if restarted:
        async with open_lane_host(tmp_path) as host:
            person.host = host
            await _resumes(person, upkeep, agent)


async def _resumes(person: Person, script: _Upkeep, agent: str) -> None:
    await _control(person, agent, "resume")
    await person.told(agent, "Written")

    async def asked_again() -> bool | None:
        await _none_failed(person, agent)
        return script.maintenances == 2 or None

    await person.until(asked_again, "the Maintenance to go on")
    await person.write(agent, _LATER)
    await person.told(agent, "Here")
    await _none_failed(person, agent)


async def test_a_message_that_waits_is_answered_when_the_person_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upkeep: _Upkeep
) -> None:
    async with _in_maintenance(tmp_path, monkeypatch, upkeep) as (person, agent):
        await _control(person, agent, "pause")
        upkeep.answers.set()
        await person.write(agent, _LATER)
        await _control(person, agent, "resume")
        await person.told(agent, "Here")
        await person.told(agent, "Written")
        await _none_failed(person, agent)


async def test_a_failed_maintenance_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _Upkeep(full=False)
    with script:
        script.refuses = _refusal("invalid_request_error")
        script.answers.set()
        async with _in_maintenance(tmp_path, monkeypatch, script) as (person, agent):

            async def failed() -> Json | None:
                state = await person.view(f"/ui-api/v1/contexts/{agent}/state")
                return state if "failed" in await _phases(person, agent) else None

            await person.until(failed, "the failed Maintenance")
            script.refuses = None
            await _control(person, agent, "retry")

            async def again() -> bool | None:
                return script.maintenances == 2 or None

            await person.until(again, "the Maintenance to run again")
            await _rests(person, agent, "succeeded", "failed", "succeeded")
