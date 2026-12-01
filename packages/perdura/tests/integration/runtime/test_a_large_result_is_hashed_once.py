"""A large Command retains its fingerprint and its idempotent receipt.

The public InstanceActor commits JSON containing fractions, large integers,
non-ASCII and non-BMP text. The stored fingerprint matches the frozen fixture
from the existing canonical representation, and a matching retry returns the
same receipt without appending another Message.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.instance_state import build_empty_instance_settings
from perdura.abi.notice.message import (
    ExternalProtocolData,
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.actor.domain_command import ObserverPublishFailure
from perdura.kernel.actor.instance import InstanceActor
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import (
    ActorScope,
    Command,
    CommandDefinition,
    CommandDefinitionRegistry,
    CommandFingerprint,
    default_fingerprint_projector,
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
from pydantic import BaseModel, ConfigDict, JsonValue
from returns.result import Result, Success

pytestmark = pytest.mark.contract_family("runtime.execution")

_RECORD = CommandName("instance.record_result")
_RECORDED = parse_message_name("instance.result_recorded")
_ROWS = 2_000


class _RecordResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    result_id: str
    result: Annotated[JsonValue, ExternalProtocolData(protocol="test.large-result")]


class _ResultRecorded(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    result_id: str


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    _RecordResult.model_validate(data)
    InstanceState.model_validate(state)
    return True


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _RecordResult.model_validate(data)
    InstanceState.model_validate(state)
    return (
        Message(
            meta=MessageMeta(
                id=MessageId(f"recorded-{command.result_id}"),
                name=_RECORDED,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("actor:backend"),
                ),
                at=OccurredAt(1.0),
            ),
            data=_ResultRecorded(result_id=command.result_id),
        ),
    )


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    _ResultRecorded.model_validate(message.data)
    return InstanceState.model_validate(state)


def _command_definitions() -> CommandDefinitionRegistry:
    registry = CommandDefinitionRegistry()
    registry.register(
        CommandDefinition(
            name=_RECORD,
            actor_scope=ActorScope.INSTANCE,
            input_model=_RecordResult,
            fingerprint_projector=default_fingerprint_projector(_RecordResult),
            authorizer=_authorize,
            decision=_decide,
            emitted_message_names=(_RECORDED,),
        )
    )
    registry.close()
    return registry


def _message_definitions() -> tuple[
    EffectiveMessageDefinitionRegistry,
    CommittedMessageDefinitionInstaller,
]:
    bootstrap = MessageDefinitionRegistry()
    bootstrap.register(
        MessageDefinition(
            name=_RECORDED,
            scope=MessageScope.INSTANCE,
            payload=_ResultRecorded,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        )
    )
    bootstrap.close()
    return compose_effective_message_definition_registry(bootstrap)


class _NoPublications:
    async def load(
        self,
        message: Message,
        state: BaseModel,
    ) -> ValidatedMessageDefinitionPublication:
        del state
        raise AssertionError(
            "_NoPublications.load: this log commits no publication; "
            f"message_id={message.meta.id!r}"
        )


class _Observer:
    def publish(
        self,
        through_position: LogPosition,
    ) -> Result[None, ObserverPublishFailure]:
        del through_position
        return Success(None)


def _large_result(seed: int) -> JsonValue:
    return {
        "stdout": "total 42 drwxr-xr-x fichier-\u00e9 \U0001f600\n" * _ROWS,
        "rows": [
            {
                "id": row,
                "name": f"row-{row}-{seed}",
                "score": row / 7,
                "checksum": 2**60 + row,
                "ok": row % 2 == 0,
                "note": None,
            }
            for row in range(_ROWS)
        ],
    }


def _command(command_id: str, *, seed: int) -> Command:
    return Command(
        command_id=CommandId(command_id),
        name=_RECORD,
        data=_RecordResult(result_id=command_id, result=_large_result(seed)),
    )


@pytest.mark.anyio
async def test_a_large_result_keeps_its_stored_fingerprint_and_idempotent_receipt(
    tmp_path: Path,
) -> None:
    message_definitions, publication_installer = _message_definitions()
    log = await SQLiteMessageLog.open(
        tmp_path / "instance.db",
        definitions=message_definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    first = _command("result-1", seed=1)
    async with InstanceActor.running(
        message_log=log,
        commands=_command_definitions(),
        message_definitions=message_definitions,
        publication_loader=_NoPublications(),
        publication_installer=publication_installer,
        initial_state=InstanceState(
            log_position=LogPosition(0),
            settings=build_empty_instance_settings(),
        ),
        observer=_Observer(),
        mailbox_capacity=4,
    ) as actor:
        committed = await actor.ref.ask(first, deadline=actor_test_deadline())
        retried = await actor.ref.ask(
            _command("result-1", seed=1), deadline=actor_test_deadline()
        )
        await actor.ref.ask(
            _command("result-2", seed=2), deadline=actor_test_deadline()
        )
        stored = await log.read_command_receipt(first.command_id)
        assert actor.state.log_position == LogPosition(2)

    assert retried == committed
    assert stored is not None
    assert stored.command_fingerprint == CommandFingerprint(
        f"{0xED43FC92B5290FCD31D5673B2164F5F58924224C023DAD71410957E4D1689843:064x}"
    )
