from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.host_environment import TEST_HOST_DEFAULTS
from helpers.instance_state import build_empty_instance_state
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.actor_state_recovery import recover_instance_state
from perdura.kernel.actor.domain_command import ObserverPublishFailure
from perdura.kernel.actor.instance import InstanceActor
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.instance.context_provisioning_definitions import (
    PROVISION_CONTEXT,
    ProvisionContext,
)
from perdura.kernel.instance.definitions import (
    build_instance_command_definitions,
    build_instance_message_definitions,
)
from perdura.kernel.instance.setup import CHANGE_SETUP_PHASE_NAME, ChangeSetupPhase
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    ValidatedMessageDefinitionPublication,
    compose_effective_message_definition_registry,
)
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)
from perdura.primitive.setup_phase import SetupPhase
from pydantic import BaseModel
from returns.result import Result, Success

from packages.perdura.tests.helpers.actor_deadline import actor_test_deadline


def _resource_invalid(record: ResourceRecord, state: BaseModel) -> bool:
    del record, state
    return False


class _NoPublications:
    async def load(
        self, message: Message, state: BaseModel
    ) -> ValidatedMessageDefinitionPublication:
        del state
        raise AssertionError(
            "test_instance_state_restart:_NoPublications.load: unexpected "
            f"publication message_id={message.meta.id!r}"
        )


class _Observer:
    def publish(
        self,
        through_position: LogPosition,
    ) -> Result[None, ObserverPublishFailure]:
        return Success(None)


def _setup_command() -> Command:
    return Command(
        command_id=CommandId("setup-incomplete"),
        name=CHANGE_SETUP_PHASE_NAME,
        data=ChangeSetupPhase(
            phase=SetupPhase.INCOMPLETE,
            message_id=MessageId("setup-incomplete-message"),
            occurred_at=OccurredAt(10.0),
            caused_by=None,
        ),
    )


def _provision_context_command() -> Command:
    context_id = ContextId("context-1")
    return Command(
        command_id=CommandId("provision-context-1"),
        name=PROVISION_CONTEXT,
        data=ProvisionContext(
            intent=ContextProvisioningIntent(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                operation_id=OperationId("create-context-1"),
                title="First Context",
                instructions="Prove deterministic restart",
                initial_responsible=responsible_descriptor(context_id),
                initial_declarations=ContextDeclarations(),
                parent_endpoint=None,
            ),
            message_id=MessageId("provision-context-1-message"),
            occurred_at=OccurredAt(20.0),
        ),
    )


async def _recover(path: Path) -> InstanceState:
    bootstrap = build_instance_message_definitions()
    definitions, installer = compose_effective_message_definition_registry(bootstrap)
    message_log = await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    try:
        return (
            await recover_instance_state(
                message_log,
                host_defaults=TEST_HOST_DEFAULTS,
            )
        ).state
    finally:
        await message_log.close()


@pytest.mark.anyio
async def test_instance_state_restart_rebuilds_setup_and_context_directory(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    bootstrap = build_instance_message_definitions()
    definitions, installer = compose_effective_message_definition_registry(bootstrap)
    message_log = await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )

    async with InstanceActor.running(
        message_log=message_log,
        commands=build_instance_command_definitions(
            message_definitions=definitions,
            resource_integrity_validator=_resource_invalid,
        ),
        message_definitions=definitions,
        publication_loader=_NoPublications(),
        publication_installer=installer,
        initial_state=build_empty_instance_state(),
        observer=_Observer(),
        mailbox_capacity=2,
    ) as actor:
        await actor.ref.ask(_setup_command(), deadline=actor_test_deadline())
        await actor.ref.ask(
            _provision_context_command(), deadline=actor_test_deadline()
        )
        live_state = actor.state

    recovered_state = await _recover(path)

    assert live_state.log_position == LogPosition(2)
    assert recovered_state == live_state
    assert recovered_state.setup.phase is SetupPhase.INCOMPLETE
    assert tuple(
        entry.intent.context_id for entry in recovered_state.contexts.entries
    ) == (ContextId("context-1"),)


pytestmark = pytest.mark.contract_family("runtime.context")
