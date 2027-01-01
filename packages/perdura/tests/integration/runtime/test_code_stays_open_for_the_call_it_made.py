"""Code ends after the calls it made, however long one of them takes.

The secret store never answers for one value, as a keychain does that waits for a
person. The code stops waiting for it and has nothing more to do.
"""

from __future__ import annotations

from pathlib import Path
from threading import Event

import pytest
from anyio import to_thread
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Person
from helpers.queued_inference import configure_local_provider
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.app.secret_operations import SecretBindingKey
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.primitive.identities import CommandId, SecretRevision

pytestmark = pytest.mark.anyio

_ASK = "Keep this value"
_MEANWHILE = "Are you there?"
_AFTERWARDS = "What did you keep?"
_GIVES_UP = """import asyncio
kept = workspace.secrets.store('slow-key', 'value')
try:
    async with asyncio.timeout(1):
        await kept
except TimeoutError:
    await me.dashboard.send('Gave up waiting')
"""
_LISTS = "await me.dashboard.send(f'Kept {[row[\"name\"] for row in await workspace.secrets.list()]}')"


async def test_a_cancel_ends_code_whose_call_never_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers, written = Event(), Event()
    write = SecretOperationBackend.set

    def waits_for_a_person(
        self: SecretOperationBackend,
        command_id: CommandId,
        binding: SecretBindingKey,
        plaintext: str,
    ) -> SecretRevision:
        if binding.name != "slow-key":
            return write(self, command_id, binding, plaintext)
        answers.wait()
        revision = write(self, command_id, binding, plaintext)
        written.set()
        return revision

    monkeypatch.setattr(SecretOperationBackend, "set", waits_for_a_person)
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, _GIVES_UP, background=True)
        script.when(_MEANWHILE, "await me.dashboard.send('I am here')")
        script.when(_AFTERWARDS, _LISTS)
        try:
            async with open_lane_host(tmp_path) as host:
                person = Person(host)
                agent = await person.workspace("Jobs")

                async def code() -> tuple[object, object]:
                    """How the code fares, and the call it made of the store."""

                    [run] = [
                        run
                        for run in await person.code_runs(agent)
                        if any(
                            name == "workspace.secrets.store"
                            for name, *_ in run["calls"]
                        )
                    ]
                    [outcome] = [
                        outcome
                        for name, outcome, _error in run["calls"]
                        if name == "workspace.secrets.store"
                    ]
                    return run["status"], outcome

                await person.write(agent, _ASK)
                await person.told(agent, "Gave up waiting")
                await person.write(agent, _MEANWHILE)
                await person.told(agent, "I am here")
                await person.rests(agent)
                assert await code() == ("running", None)

                state = await person.view(f"/ui-api/v1/contexts/{agent}/state")
                await person.change(
                    "POST",
                    f"/ui-api/v1/contexts/{agent}:cancel",
                    {"expected_revision": state["control_revision"]},
                )

                async def is_over() -> bool | None:
                    return (await code())[0] == "cancelled" or None

                await person.until(is_over, "the cancelled code to end")

                # The store answers late, and nothing takes the value any more.
                answers.set()
                assert await to_thread.run_sync(
                    written.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                await person.write(agent, _AFTERWARDS)
                assert await person.told(agent, "Kept ") == "Kept []"
        finally:
            answers.set()
