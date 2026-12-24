"""A Plugin-declared Instance fact still changes what its reducer changes.

A Plugin declares an Instance fact with a reducer over the whole Instance
state. The writer applies that reducer to the state the Command found, writes
the rows of every object it replaced with the fact and its receipt, and the
restarted Instance holds the same objects.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.host_environment import TEST_HOST_DEFAULTS
from helpers.instance_state import build_empty_instance_state
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.infra.persistence.message_log.current_state_record import (
    read_current_state_partitions,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.actor_state_recovery import recover_instance_state
from perdura.kernel.actor.domain_command import ObserverPublishFailure
from perdura.kernel.actor.instance import InstanceActor
from perdura.kernel.actor.instance_current_state import instance_partition_rows
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.definitions import instance_message_definitions
from perdura.kernel.messaging.actor_current_state import (
    ActorStateOwnerId,
    ActorStatePartition,
)
from perdura.kernel.messaging.actor_state_partitions import INSTANCE_STATE_PARTITIONS
from perdura.kernel.messaging.command import (
    ActorScope,
    Command,
    CommandDefinition,
    CommandDefinitionRegistry,
    FingerprintProjector,
)
from perdura.kernel.messaging.definition_installation import (
    CommittedMessageDefinitionInstaller,
    EffectiveMessageDefinitionRegistry,
    ValidatedMessageDefinitionPublication,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict
from returns.result import Result, Success

from packages.perdura.tests.helpers.actor_deadline import actor_test_deadline

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.storage")]

_COMMAND = CommandName("plugin.memory.pin_seed")
_FACT = parse_message_name("plugin.memory.seed_pinned")


class _PinSeed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seed: int


def _pin_seed(state: BaseModel, message: Message) -> BaseModel:
    """The Plugin's own reducer: it replaces the Instance settings object."""

    current = InstanceState.model_validate(state)
    pinned = _PinSeed.model_validate(message.data)
    return current.model_copy(
        update={"settings": current.settings.model_copy(update={"seed": pinned.seed})}
    )


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _PinSeed.model_validate(data)
    InstanceState.model_validate(state)
    return (
        Message(
            meta=MessageMeta(
                id=MessageId(f"seed-pinned-{command.seed}"),
                name=_FACT,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("plugin:memory"),
                ),
                at=OccurredAt(1.0),
            ),
            data=command,
        ),
    )


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    del data, state
    return True


def _definitions() -> tuple[
    EffectiveMessageDefinitionRegistry, CommittedMessageDefinitionInstaller
]:
    registry = MessageDefinitionRegistry()
    for definition in instance_message_definitions():
        registry.register(definition)
    registry.register(
        MessageDefinition(
            name=_FACT,
            scope=MessageScope.INSTANCE,
            payload=_PinSeed,
            schema_version=SchemaVersion(1),
            reducer=_pin_seed,
        )
    )
    registry.close()
    return compose_effective_message_definition_registry(registry)


def _commands() -> CommandDefinitionRegistry:
    registry = CommandDefinitionRegistry()
    registry.register(
        CommandDefinition(
            name=_COMMAND,
            actor_scope=ActorScope.INSTANCE,
            input_model=_PinSeed,
            fingerprint_projector=FingerprintProjector(
                projection_model=_PinSeed,
                covered_input_fields=("seed",),
                project=_PinSeed.model_validate,
            ),
            authorizer=_authorize,
            decision=_decide,
            emitted_message_names=(_FACT,),
        )
    )
    registry.close()
    return registry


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


async def _open(path: Path) -> SQLiteMessageLog:
    return await SQLiteMessageLog.open(
        path,
        definitions=_definitions()[0],
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )


def _settings_rows(path: Path) -> tuple[str, ...]:
    materialization = read_current_state_partitions(
        path,
        scope=MessageScope.INSTANCE,
        partitions=(ActorStatePartition.INSTANCE_SETTINGS,),
    )
    return tuple(
        str(record.payload_json)
        for record in materialization.records_for_partition(
            ActorStatePartition.INSTANCE_SETTINGS
        )
    )


async def test_a_plugin_fact_writes_the_objects_its_reducer_replaced(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    definitions, installer = _definitions()
    async with InstanceActor.running(
        message_log=await _open(path),
        commands=_commands(),
        message_definitions=definitions,
        publication_loader=_NoPublications(),
        publication_installer=installer,
        initial_state=build_empty_instance_state(),
        observer=_Observer(),
        mailbox_capacity=2,
    ) as actor:
        await actor.ref.ask(
            Command(
                command_id=CommandId("pin-seed"), name=_COMMAND, data=_PinSeed(seed=41)
            ),
            deadline=actor_test_deadline(),
        )
        live = actor.state

    assert live.settings.seed == 41
    assert live.log_position == LogPosition(1)
    stored = _settings_rows(path)
    assert any('"seed":41' in payload for payload in stored)

    log = await _open(path)
    try:
        recovered = (
            await recover_instance_state(log, host_defaults=TEST_HOST_DEFAULTS)
        ).state
    finally:
        await log.close()
    assert recovered == live
    assert all(
        instance_partition_rows(recovered, partition)
        == instance_partition_rows(live, partition)
        for partition in INSTANCE_STATE_PARTITIONS
    )
