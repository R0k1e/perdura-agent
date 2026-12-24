"""An Instance Command writes the rows of the objects it changes, once.

Each Command commits its facts, the changed rows and its receipt in one
transaction and then replaces the in-process objects; the rows on disk are
always the rows the in-process state holds, a replayed Command writes nothing
again, and a Command interrupted while committing leaves nothing behind.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import anyio
import pytest
from helpers.host_environment import TEST_HOST_DEFAULTS
from helpers.instance_state import build_empty_instance_state
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewaySession,
    GatewaySessionId,
    gateway_profile_id,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.infra.persistence.message_log.current_state_record import (
    read_current_state_partitions,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.actor_state_recovery import recover_instance_state
from perdura.kernel.actor.domain_command import ObserverPublishFailure
from perdura.kernel.actor.instance import InstanceActor
from perdura.kernel.actor.instance_current_state import instance_partition_rows
from perdura.kernel.actor.ref import ActorClosedError
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.definitions import (
    build_instance_command_definitions,
    build_instance_message_definitions,
)
from perdura.kernel.instance.gateways import (
    REGISTER_GATEWAY_PROFILE,
    REGISTER_GATEWAY_SESSION,
    REMOVE_GATEWAY_PROFILE,
    REMOVE_GATEWAY_SESSION,
    RegisterGatewayProfile,
    RegisterGatewaySession,
    RemoveGatewayProfile,
    RemoveGatewaySession,
)
from perdura.kernel.instance.settings_models import (
    CHANGE_INSTANCE_SETTINGS_NAME,
    ChangeInstanceSettings,
    InstanceSettingsPatch,
)
from perdura.kernel.instance.setup import CHANGE_SETUP_PHASE_NAME, ChangeSetupPhase
from perdura.kernel.messaging.actor_current_state import (
    ActorStateOwnerId,
    ActorStateRecordValue,
)
from perdura.kernel.messaging.actor_state_partitions import INSTANCE_STATE_PARTITIONS
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    ValidatedMessageDefinitionPublication,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.message_log import CommandIdReuseDetected
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import CommandId, LogPosition, MessageId, OccurredAt
from perdura.primitive.setup_phase import SetupPhase
from pydantic import BaseModel
from returns.result import Result, Success

from packages.perdura.tests.helpers.actor_deadline import actor_test_deadline

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.storage")]

_SLEEP_TARGET = "perdura.infra.persistence.message_log.sqlite.anyio.sleep"
_OWNER = IMProfileOwner.instance()


class _NoPublications:
    async def load(
        self, message: Message, state: BaseModel
    ) -> ValidatedMessageDefinitionPublication:
        del state
        raise AssertionError(f"unexpected publication {message.meta.id!r}")


class _Observer:
    def publish(
        self, through_position: LogPosition
    ) -> Result[None, ObserverPublishFailure]:
        del through_position
        return Success(None)


def _resource_valid(record: ResourceRecord, state: BaseModel) -> bool:
    del record, state
    return True


async def _open(path: Path) -> SQLiteMessageLog:
    definitions, _installer = compose_effective_message_definition_registry(
        build_instance_message_definitions()
    )
    return await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )


def _running(log: SQLiteMessageLog, state: InstanceState):
    definitions, installer = compose_effective_message_definition_registry(
        build_instance_message_definitions()
    )
    return InstanceActor.running(
        message_log=log,
        commands=build_instance_command_definitions(
            message_definitions=definitions,
            resource_integrity_validator=_resource_valid,
        ),
        message_definitions=definitions,
        publication_loader=_NoPublications(),
        publication_installer=installer,
        initial_state=state,
        observer=_Observer(),
        mailbox_capacity=2,
    )


async def _recover(path: Path) -> InstanceState:
    log = await _open(path)
    try:
        return (
            await recover_instance_state(log, host_defaults=TEST_HOST_DEFAULTS)
        ).state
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
        _command(
            8,
            REMOVE_GATEWAY_PROFILE,
            RemoveGatewayProfile(
                profile_id=profiles[1].profile_id,
                message_id=MessageId("rows-profile-removed"),
                occurred_at=at,
            ),
        ),
        _settings(9, 12),
    )


def _stored_rows(path: Path) -> dict[object, tuple[tuple[str, int, str], ...]]:
    materialization = read_current_state_partitions(
        path, scope=MessageScope.INSTANCE, partitions=INSTANCE_STATE_PARTITIONS
    )
    return {
        partition: tuple(
            (str(record.record_key), record.ordinal, str(record.payload_json))
            for record in materialization.records_for_partition(partition)
        )
        for partition in INSTANCE_STATE_PARTITIONS
    }


def _state_rows(state: InstanceState) -> dict[object, tuple[tuple[str, int, str], ...]]:
    return {
        partition: tuple(
            (str(key), ordinal, str(value.payload_json))
            for ordinal, (key, payload) in enumerate(
                instance_partition_rows(state, partition)
            )
            for value in (
                ActorStateRecordValue.capture(
                    partition=partition,
                    record_key=key,
                    ordinal=ordinal,
                    payload=payload,
                ),
            )
        )
        for partition in INSTANCE_STATE_PARTITIONS
    }


def _snapshot(path: Path) -> tuple[object, ...]:
    with sqlite_transaction(path) as connection:
        return (
            tuple(connection.execute("SELECT * FROM actor_state_record ORDER BY 1, 2")),
            tuple(connection.execute("SELECT * FROM actor_state_root")),
            tuple(connection.execute("SELECT seq, message_id FROM message_log")),
        )


async def test_each_command_leaves_the_rows_its_state_holds(tmp_path: Path) -> None:
    path = tmp_path / "domain.db"
    async with _running(await _open(path), build_empty_instance_state()) as actor:
        for command in _commands():
            await actor.ref.ask(command, deadline=actor_test_deadline())
            assert _stored_rows(path) == _state_rows(actor.state)
        live = actor.state

    assert live.log_position == LogPosition(len(_commands()))
    assert tuple(session.session_id for session in live.gateways.sessions) == (
        _session_id("b-room"),
    )
    assert {
        profile.connection_name: profile.retired for profile in live.gateways.profiles
    } == {"main": False, "second": True}
    assert await _recover(path) == live


async def test_a_replayed_command_writes_nothing_again(tmp_path: Path) -> None:
    path = tmp_path / "domain.db"
    async with _running(await _open(path), build_empty_instance_state()) as actor:
        first = await actor.ref.ask(_settings(1, 5), deadline=actor_test_deadline())
        committed = _snapshot(path)
        again = await actor.ref.ask(_settings(1, 5), deadline=actor_test_deadline())
        assert again == first
        assert _snapshot(path) == committed
        with pytest.raises(CommandIdReuseDetected):
            await actor.ref.ask(_settings(1, 6), deadline=actor_test_deadline())
        assert actor.state.settings.seed == 5

    recovered = await _recover(path)
    async with _running(await _open(path), recovered) as actor:
        after_restart = await actor.ref.ask(
            _settings(1, 5), deadline=actor_test_deadline()
        )
    assert after_restart == first
    assert _snapshot(path) == committed


async def test_a_command_interrupted_while_committing_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "domain.db"
    async with _running(await _open(path), build_empty_instance_state()) as actor:
        await actor.ref.ask(_settings(1, 5), deadline=actor_test_deadline())
    before = _snapshot(path)
    recovered = await _recover(path)

    entered_backoff = anyio.Event()

    async def hang(seconds: float) -> None:
        del seconds
        entered_backoff.set()
        await anyio.sleep_forever()

    monkeypatch.setattr(_SLEEP_TARGET, hang)
    log = await _open(path)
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
                    async with _running(log, recovered) as actor:
                        host.start_soon(_ask, actor, _settings(2, 6))
                        await anyio.sleep_forever()

                host.start_soon(serve)
                await entered_backoff.wait()
                host.cancel_scope.cancel()
    finally:
        lock.close()

    assert _snapshot(path) == before
    assert await _recover(path) == recovered
