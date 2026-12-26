"""An Instance Command writes the rows of the objects it changes, once.

Each Command commits its facts, the changed rows and its receipt in one
transaction and then shows readers the new objects; the rows on disk are
always the rows readers see, a replayed Command writes nothing
again, and a Command interrupted while committing leaves nothing behind.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from anyio.abc import TaskGroup
from helpers.instance_actor import committed_rows, open_instance_log, running_instance
from helpers.instance_rows import views
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewaySession,
    GatewaySessionId,
    gateway_profile_id,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.kernel.actor.instance import InstanceActor
from perdura.kernel.actor.ref import ActorClosedError
from perdura.kernel.instance.gateways import (
    REGISTER_GATEWAY_PROFILE,
    REGISTER_GATEWAY_SESSION,
    REMOVE_GATEWAY_SESSION,
    RegisterGatewayProfile,
    RegisterGatewaySession,
    RemoveGatewaySession,
)
from perdura.kernel.instance.rows import InstanceRows, InstanceTransaction
from perdura.kernel.instance.settings_models import (
    CHANGE_INSTANCE_SETTINGS_NAME,
    ChangeInstanceSettings,
    InstanceSettingsPatch,
)
from perdura.kernel.instance.setup import CHANGE_SETUP_PHASE_NAME, ChangeSetupPhase
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.command_registry import CommandFingerprint
from perdura.kernel.messaging.message_log import CommandIdReuseDetected
from perdura.kernel.messaging.rows import RowStore
from perdura.primitive.identities import CommandId, LogPosition, MessageId, OccurredAt
from perdura.primitive.setup_phase import SetupPhase
from pydantic import BaseModel

from packages.perdura.tests.helpers.actor_deadline import actor_test_deadline

pytestmark = pytest.mark.anyio

_SLEEP_TARGET = "perdura.infra.persistence.message_log.sqlite.anyio.sleep"
_OWNER = IMProfileOwner.instance()


async def _recover(path: Path) -> InstanceRows:
    log = await open_instance_log(path)
    try:
        return await committed_rows(log)
    finally:
        await log.close()


def _profile(name: str) -> GatewayProfile:
    return GatewayProfile(
        profile_id=gateway_profile_id(_OWNER, "telegram", name),
        owner=_OWNER,
        platform="telegram",
        connection_name=name,
    )


def _session_id(room: str) -> GatewaySessionId:
    return GatewaySessionId(im_session_endpoint_id("telegram", "main", room))


def _command(index: int, name: object, data: BaseModel) -> Command:
    return Command(command_id=CommandId(f"rows-{index}"), name=name, data=data)  # type: ignore[arg-type]


def _settings(index: int, seed: int) -> Command:
    return _command(
        index,
        CHANGE_INSTANCE_SETTINGS_NAME,
        ChangeInstanceSettings(
            patch=InstanceSettingsPatch(seed=seed),
            message_id=MessageId(f"rows-settings-{index}"),
            occurred_at=OccurredAt(float(index)),
            caused_by=None,
        ),
    )


def _commands() -> tuple[Command, ...]:
    """Commands that add, replace, move and delete records in several objects."""

    at = OccurredAt(1.0)
    profiles = (_profile("main"), _profile("second"))
    sessions = tuple(
        GatewaySession(
            session_id=_session_id(room),
            profile_id=profiles[0].profile_id,
            platform="telegram",
            connection_name="main",
        )
        for room in ("b-room", "a-room")
    )
    return (
        _command(
            1,
            CHANGE_SETUP_PHASE_NAME,
            ChangeSetupPhase(
                phase=SetupPhase.INCOMPLETE,
                message_id=MessageId("rows-setup"),
                occurred_at=at,
                caused_by=None,
            ),
        ),
        _settings(2, 11),
        *(
            _command(
                3 + offset,
                REGISTER_GATEWAY_PROFILE,
                RegisterGatewayProfile(
                    profile=profile,
                    message_id=MessageId(f"rows-profile-{offset}"),
                    occurred_at=at,
                ),
            )
            for offset, profile in enumerate(profiles)
        ),
        *(
            _command(
                5 + offset,
                REGISTER_GATEWAY_SESSION,
                RegisterGatewaySession(
                    session=session,
                    message_id=MessageId(f"rows-session-{offset}"),
                    occurred_at=at,
                ),
            )
            for offset, session in enumerate(sessions)
        ),
        _command(
            7,
            REMOVE_GATEWAY_SESSION,
            RemoveGatewaySession(
                session_id=_session_id("a-room"),
                message_id=MessageId("rows-session-removed"),
                occurred_at=at,
            ),
        ),
        _settings(9, 12),
    )


def _snapshot(path: Path) -> tuple[object, ...]:
    with sqlite_transaction(path) as connection:
        return (
            tuple(connection.execute("SELECT * FROM object ORDER BY number")),
            tuple(
                connection.execute("SELECT * FROM object_lookup ORDER BY 1, 2, 3, 4")
            ),
            tuple(connection.execute("SELECT seq, message_id FROM message_log")),
        )


async def test_each_command_leaves_the_rows_its_readers_see(tmp_path: Path) -> None:
    path = tmp_path / "domain.db"
    async with running_instance(path) as actor:
        for command in _commands():
            await actor.ref.ask(command, deadline=actor_test_deadline())
            assert views(await _recover(path)) == views(actor.state)
        live = actor.state

    assert live.log_position == LogPosition(len(_commands()))
    assert tuple(session.session_id for session in live.gateways.sessions) == (
        _session_id("b-room"),
    )
    assert views(await _recover(path)) == views(live)


async def test_a_command_rewrites_only_the_rows_it_changes(tmp_path: Path) -> None:
    path = tmp_path / "domain.db"
    async with running_instance(path) as actor:
        for command in _commands():
            await actor.ref.ask(command, deadline=actor_test_deadline())
        with sqlite_transaction(path) as connection:
            before = set(connection.execute("SELECT kind, key, body FROM object"))
        await actor.ref.ask(_settings(20, 77), deadline=actor_test_deadline())

    with sqlite_transaction(path) as connection:
        after = set(connection.execute("SELECT kind, key, body FROM object"))
        changed = connection.execute(
            "SELECT DISTINCT kind FROM object WHERE changed = "
            "(SELECT max(seq) FROM message_log)"
        ).fetchall()
    assert {kind for kind, _key, _body in before ^ after} == {"settings"}
    assert changed == [("settings",)]


async def test_a_replayed_command_writes_nothing_again(tmp_path: Path) -> None:
    path = tmp_path / "domain.db"
    async with running_instance(path) as actor:
        first = await actor.ref.ask(_settings(1, 5), deadline=actor_test_deadline())
        committed = _snapshot(path)
        again = await actor.ref.ask(_settings(1, 5), deadline=actor_test_deadline())
        assert again == first
        assert _snapshot(path) == committed
        with pytest.raises(CommandIdReuseDetected):
            await actor.ref.ask(_settings(1, 6), deadline=actor_test_deadline())
        assert actor.state.settings.seed == 5

    async with running_instance(path) as actor:
        after_restart = await actor.ref.ask(
            _settings(1, 5), deadline=actor_test_deadline()
        )
    assert after_restart == first
    assert _snapshot(path) == committed


async def test_a_command_interrupted_while_committing_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "domain.db"
    async with running_instance(path) as actor:
        await actor.ref.ask(_settings(1, 5), deadline=actor_test_deadline())
    before = _snapshot(path)
    recovered = await _recover(path)

    entered_backoff = anyio.Event()

    async def hang(seconds: float) -> None:
        del seconds
        entered_backoff.set()
        await anyio.sleep_forever()

    monkeypatch.setattr(_SLEEP_TARGET, hang)
    log = await open_instance_log(path)
    lock = sqlite3.connect(path, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    lock.execute("BEGIN IMMEDIATE")
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with anyio.create_task_group() as host:

                async def _ask(actor: InstanceActor, command: Command) -> None:
                    # The Actor stops under the Command; its caller sees it closed.
                    with pytest.raises(ActorClosedError):
                        await actor.ref.ask(command, deadline=actor_test_deadline())

                async def serve() -> None:
                    async with running_instance(log) as actor:
                        host.start_soon(_ask, actor, _settings(2, 6))
                        await anyio.sleep_forever()

                host.start_soon(serve)
                await entered_backoff.wait()
                host.cancel_scope.cancel()
    finally:
        lock.close()

    assert _snapshot(path) == before
    assert views(await _recover(path)) == views(recovered)


@pytest.mark.parametrize("recorded", [False, True])
async def test_a_writer_stopped_inside_a_command_answers_everyone_who_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: bool
) -> None:
    """The stop covers the writer and the caller it took a Command from."""

    path = tmp_path / "domain.db"
    async with running_instance(path) as actor:
        await actor.ref.ask(_settings(1, 5), deadline=actor_test_deadline())
    before = _snapshot(path)

    log = await open_instance_log(path)
    execute = log.execute
    inside = anyio.Event()

    async def cut_off(
        command: Command,
        fingerprint: CommandFingerprint,
        run: Callable[[RowStore, LogPosition], InstanceTransaction],
    ) -> None:
        if recorded:
            await execute(command, fingerprint, run)
        inside.set()
        await anyio.sleep_forever()

    monkeypatch.setattr(log, "execute", cut_off)
    answers: dict[str, str] = {}

    async def ask(actor: InstanceActor, who: str, command: Command) -> None:
        with pytest.raises(ActorClosedError) as answer:
            await actor.ref.ask(command, deadline=actor_test_deadline())
        answers[who] = str(answer.value)

    async def serve(others: TaskGroup) -> None:
        async with running_instance(log) as actor:
            others.start_soon(ask_behind, actor)
            await ask(actor, "cut off", _settings(2, 6))

    async def ask_behind(actor: InstanceActor) -> None:
        await inside.wait()
        await ask(actor, "queued", _settings(3, 7))
        await ask(actor, "late", _settings(4, 8))

    async with anyio.create_task_group() as others:
        async with anyio.create_task_group() as host:
            host.start_soon(serve, others)
            await inside.wait()
            await anyio.wait_all_tasks_blocked()
            host.cancel_scope.cancel()

    unknown = "InstanceActor has closed; whether this ask took effect is not known here"
    assert answers == {
        "cut off": unknown,
        "queued": unknown,
        "late": "InstanceActor is closed and rejects new asks",
    }
    assert (_snapshot(path) != before) is recorded
    # Whoever repeats the Command by its own identity gets it done once.
    async with running_instance(path) as actor:
        await actor.ref.ask(_settings(2, 6), deadline=actor_test_deadline())
        once = _snapshot(path)
        await actor.ref.ask(_settings(2, 6), deadline=actor_test_deadline())
    assert _snapshot(path) == once != before
