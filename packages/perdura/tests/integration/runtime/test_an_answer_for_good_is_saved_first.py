"""An answer that allows for good is in Settings before it is recorded.

A command outside the sandbox leaves one Host file per run, so the files say how
often it ran.
"""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Iterator
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import pytest
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.person_at_the_host import AgentScript, Person
from helpers.queued_inference import configure_local_provider
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    EscalationKind,
    GrantExtent,
)
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.kernel.communication.interaction_commands import RESOLVE_INTERACTION
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.instance.settings_models import (
    ChangeAlwaysAllow,
    ChangeInstanceSettings,
)
from perdura.kernel.messaging.command import Command

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]


@pytest.fixture
def host_files() -> Iterator[Path]:
    # Host files must not live in the Task's private IPC or /tmp views.
    with tempfile.TemporaryDirectory(
        prefix="perdura-answer-for-good-", dir="/var/tmp"
    ) as directory:
        yield Path(directory).resolve()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="mktemp creates one empty file in the test's own folder; nothing is installed.",
)
def _leave_a_mark(folder: Path) -> str:
    # Each run leaves a file of its own. A shell would run any code, and such a
    # program is never offered for good.
    return (
        'await shell.external(["/usr/bin/mktemp", "ran.XXXXXX"],'
        f' justification="Leave a mark.", cwd={str(folder)!r})'
    )


def _runs(folder: Path) -> int:
    return len(list(folder.glob("ran.*")))


def _is_answer(command: Command) -> bool:
    return command.name == RESOLVE_INTERACTION


def _is_entry(command: Command) -> bool:
    return isinstance(command.data, ChangeAlwaysAllow)


def _names_the_command(command: Command) -> bool:
    return "ran.XXXXXX" in command.data.model_dump_json()


def _hold_between_the_two_writes(root: Path, connection: Connection, cut: str) -> None:
    """Answer for good, and hold once the first of the two writes is stored."""

    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        with AgentScript() as script:
            await configure_local_provider(root, script.port, monkeypatch)
            script.when("Leave a mark", _leave_a_mark(Path(cut)))
            async with open_lane_host(root) as host:
                person = Person(host)
                agent = await person.personal()
                await person.write(agent, "Leave a mark")
                [card] = await person.asked(agent)
                record, save = (
                    ContextCommandAdmission.submit_held,
                    InstanceLifecycle.submit_instance,
                )

                async def record_and_hold(self, context_id, command, *, deadline):
                    stored = await record(self, context_id, command, deadline=deadline)
                    if _is_answer(command):
                        hold_host_at_cut(connection, agent.encode())
                    return stored

                async def save_and_hold(self, command):
                    stored = await save(self, command)
                    if _is_entry(command):
                        hold_host_at_cut(connection, agent.encode())
                    return stored

                monkeypatch.setattr(
                    ContextCommandAdmission, "submit_held", record_and_hold
                )
                monkeypatch.setattr(InstanceLifecycle, "submit_instance", save_and_hold)
                await person.approve(agent, card, "always")

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


async def test_a_host_killed_while_it_stores_the_answer_still_runs_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_files: Path
) -> None:
    store = tmp_path / "instance"
    agent = (
        await kill_host_at_cut(_hold_between_the_two_writes, store, str(host_files))
    ).decode()
    assert _runs(host_files) == 0
    with AgentScript() as script:
        await configure_local_provider(store, script.port, monkeypatch)
        async with open_lane_host(store) as host:
            person = Person(host)

            async def ended() -> list[tuple[object, ...]] | None:
                for card in await person.cards(agent):
                    await person.approve(agent, card, "always")
                calls = [
                    call
                    for run in await person.code_runs(agent)
                    for call in run["calls"]
                    if call[0] == "shell.external"
                ]
                return calls if calls and all(call[1] for call in calls) else None

            calls = await person.until(ended, "the command to end")
    # The call and the command it started.
    assert {call[1] for call in calls} == {"succeeded"}, calls
    assert _runs(host_files) == 1


async def test_an_answer_that_is_not_recorded_leaves_settings_as_they_were(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_files: Path
) -> None:
    """A recorded one sent again brings back no entry removed since."""

    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when("Leave a mark", _leave_a_mark(host_files))
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            settings = host_server_state(host.app).services.runtime
            agent = await person.personal()
            await person.write(agent, "Leave a mark")
            [card] = await person.asked(agent)
            record = ContextCommandAdmission.submit_held
            entries_at_the_refusal = []

            async def refuse(self, context_id, command, *, deadline):
                if _is_answer(command):
                    entries_at_the_refusal.append(settings.state.settings.always_allow)
                    raise ContextCommandRefused("The answer is refused")
                return await record(self, context_id, command, deadline=deadline)

            async def answer(key: str) -> int:
                sent = await host.http.post(
                    f"/ui-api/v1/contexts/{agent}/channels/messages/respond",
                    json={
                        "channel_id": card["channel"],
                        "reply_to_message_id": card["message_id"],
                        "response": {"intent": "approval", "decision": "always"},
                    },
                    headers=headers(key, key),
                )
                return sent.status_code

            with monkeypatch.context() as refusing:
                refusing.setattr(ContextCommandAdmission, "submit_held", refuse)
                assert await answer("answer") != 200
            [[entry]] = entries_at_the_refusal
            assert settings.state.settings.always_allow == ()
            assert [row["message_id"] for row in await person.cards(agent)] == [
                card["message_id"]
            ]
            assert _runs(host_files) == 0

            # The same request again is recorded, and the call runs once.
            assert await answer("answer") == 200
            assert settings.state.settings.always_allow == (entry,)
            await person.rests(agent)
            assert _runs(host_files) == 1

            await person.change(
                "PATCH",
                "/ui-api/v1/settings/instance",
                {"revoke_always_allow": [entry.model_dump(mode="json")]},
            )
            assert await answer("answer") == 200
            assert settings.state.settings.always_allow == ()


_REMOVED = AlwaysAllowEntry(kind=EscalationKind.NETWORK, target="removed.test:443")
_KEPT = AlwaysAllowEntry(
    kind=EscalationKind.WRITE_OUTSIDE,
    target="/var/tmp/kept",
    extent=GrantExtent.CONTAINING,
)


@pytest.mark.parametrize("first", ["save", "removal"])
async def test_a_save_and_a_removal_at_the_same_moment_both_stay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_files: Path, first: str
) -> None:
    """Both are on their way before either is stored, and ``first`` is stored first."""

    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when("Leave a mark", _leave_a_mark(host_files))
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            await person.change(
                "PATCH",
                "/ui-api/v1/settings/instance",
                {
                    "execution": {
                        "always_allow": [
                            entry.model_dump(mode="json") for entry in (_REMOVED, _KEPT)
                        ]
                    }
                },
            )
            agent = await person.personal()
            await person.write(agent, "Leave a mark")
            [card] = await person.asked(agent)
            settings = host_server_state(host.app).services.runtime
            store = InstanceLifecycle.submit_instance
            on_their_way = {"save": anyio.Event(), "removal": anyio.Event()}
            stored = anyio.Event()

            async def store_in_order(self, command):
                if not isinstance(
                    command.data, ChangeAlwaysAllow | ChangeInstanceSettings
                ):
                    return await store(self, command)
                adds = _names_the_command(command)
                on_their_way["save" if adds else "removal"].set()
                for each in on_their_way.values():
                    await each.wait()
                if ("save" if adds else "removal") != first:
                    await stored.wait()
                    return await store(self, command)
                receipt = await store(self, command)
                stored.set()
                return receipt

            monkeypatch.setattr(InstanceLifecycle, "submit_instance", store_in_order)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                async with anyio.create_task_group() as both:
                    both.start_soon(person.approve, agent, card, "always")
                    both.start_soon(
                        person.change,
                        "PATCH",
                        "/ui-api/v1/settings/instance",
                        {"revoke_always_allow": [_REMOVED.model_dump(mode="json")]},
                    )
            kept, saved = settings.state.settings.always_allow
            assert kept == _KEPT
            assert saved.kind is EscalationKind.SHELL_EXTERNAL
            await person.rests(agent)
            assert _runs(host_files) == 1
