"""A close that fails at first ends the work its Agent left, and starts none."""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Person
from helpers.queued_inference import configure_local_provider, shown_state
from perdura.abi.context import ContextLifecycle
from perdura.app.context_close_completion import ContextCloseCompletion
from perdura.infra.runtime import context_residency
from perdura.infra.runtime.registration import RuntimeDriverRegistry

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_ASK = "Start the long work"
_AGAIN = "Do you read me again?"
_FAILURES = 6


@pytest.fixture
def folder() -> Iterator[Path]:
    # Host files must not live in the Task's private IPC or /tmp views.
    with tempfile.TemporaryDirectory(
        prefix="perdura-close-", dir="/var/tmp"
    ) as directory:
        yield Path(directory).resolve()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="A command sleeps, and mktemp may create one empty file in the test's own folder; nothing is installed.",
)
def _leaves_work(folder: Path) -> str:
    return (
        "session = await shell.new_session()\n"
        "job = await session.spawn(['sleep', '600']).handle()\n"
        'mark = shell.external(["/usr/bin/mktemp", "ran.XXXXXX"],'
        f' justification="Leave a mark.", cwd={str(folder)!r})\n'
    )


@pytest.mark.parametrize(
    ("owner", "step"),
    [
        (ContextCloseCompletion, "begin_settlement"),
        (RuntimeDriverRegistry, "release_context"),
        (ContextCloseCompletion, "finalize"),
    ],
    ids=lambda value: value if isinstance(value, str) else value.__name__,
)
async def test_a_command_and_a_waiting_call_end_with_the_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    folder: Path,
    owner: type,
    step: str,
) -> None:
    attempts = 0
    real = getattr(owner, step)

    async def fails_at_first(self, *arguments, **options):
        nonlocal attempts
        attempts += 1
        if attempts <= _FAILURES:
            raise TimeoutError("this step did not answer")
        return await real(self, *arguments, **options)

    monkeypatch.setattr(context_residency, "TRY_AGAIN_SECONDS", 0.5)
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, _leaves_work(folder))
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Jobs")
            await person.write(agent, _ASK)
            await person.asked(agent)
            await person.rests(agent)
            requests = len(script.received_payloads)
            state = await person.view(f"/api/v1/workspaces/{agent}/lifecycle")

            monkeypatch.setattr(owner, step, fails_at_first)
            await person.change(
                "POST",
                f"/api/v1/workspaces/{agent}:archive",
                {"expected_revision": state["revision"]},
            )
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=agent,
                predicate=lambda view: view.record.lifecycle is ContextLifecycle.CLOSED,
                what="the archived workspace closed",
            )
            assert attempts > _FAILURES
            [run] = await person.code_runs(agent)
            ends = sorted(
                (name, outcome)
                for name, outcome, _error in run["calls"]
                if name in {"shell.external", "shell.session.spawn"}
            )
            assert ends == [
                ("shell.external", "cancelled"),
                ("shell.session.spawn", "outcome_unknown"),
            ]
            page = await host.http.get(f"/ui-api/v1/contexts/{agent}/code-runs")
            assert page.status_code == 200
            operations = page.json()["items"][0]["operations"]
            for name, outcome in ends:
                (call,) = (
                    item
                    for item in operations
                    if item["name"] == name and item["tool_call"]
                )
                (operation,) = (
                    item
                    for item in operations
                    if item["parent_operation_id"] == call["operation_id"]
                )
                assert (operation["name"], operation["outcome"]) == (name, outcome)
            assert run["status"] == "succeeded"
            assert await person.cards(agent) == []
        async with open_lane_host(tmp_path) as host:
            person.host = host
            assert len(script.received_payloads) == requests
            state = await person.view(f"/api/v1/workspaces/{agent}/lifecycle")
            await person.change(
                "POST",
                f"/api/v1/workspaces/{agent}:restore",
                {"expected_revision": state["revision"]},
            )
            await person.write(agent, _AGAIN)

            async def is_read() -> bool | None:
                return _AGAIN in script.asked() or None

            await person.until(is_read, "the Agent to read again")
            await person.rests(agent)
            # The person's message is all that asked the model, and the Handle it
            # is shown now says how the command ended.
            [read] = script.received_payloads[requests:]
            current = shown_state(read)
            assert "[handle:job]" in current
            assert "status=outcome_unknown" in current
    assert list(folder.iterdir()) == []
