from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from helpers.instance_rows import instance_rows
from helpers.instance_state import build_empty_instance_state
from perdura.app.gateway_session_use_cases import GatewaySessionUseCases
from perdura.kernel.instance.gateways import (
    REGISTER_GATEWAY_SESSION,
    REMOVE_GATEWAY_SESSION,
    UPDATE_GATEWAY_SESSION,
    GatewayProfileId,
    GatewaySession,
    GatewaySessionId,
    InstanceGatewayState,
    RegisterGatewaySession,
    UpdateGatewaySession,
)
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import LogPosition, MessageId, OccurredAt, OperationId


@dataclass
class _Runtime:
    state: InstanceRows = field(default_factory=build_empty_instance_state)
    submitted: list[Command] = field(default_factory=list)

    def command_time(self) -> OccurredAt:
        return OccurredAt(42.0)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.submitted.append(command)
        position = LogPosition(len(self.submitted))
        return AppendReceipt(
            first_position=position,
            last_position=position,
            message_ids=(MessageId(f"message-{position}"),),
        )


def _session() -> GatewaySession:
    return GatewaySession(
        session_id=GatewaySessionId("email:main"),
        profile_id=GatewayProfileId("email:main"),
        platform="email",
        connection_name="main",
    )


@pytest.mark.anyio
async def test_gateway_session_registration_enriches_existing_metadata() -> None:
    existing = _session()
    runtime = _Runtime(
        state=instance_rows(
            settings=build_empty_instance_state().settings,
            gateways=InstanceGatewayState(sessions=(existing,)),
        )
    )
    enriched = existing.model_copy(
        update={"title": "Project Alpha", "display_name": "Alice Chen"}
    )

    await GatewaySessionUseCases(runtime).register(
        enriched,
        operation_id=OperationId("op-enrich"),
    )

    assert [command.name for command in runtime.submitted] == [UPDATE_GATEWAY_SESSION]
    updated = UpdateGatewaySession.model_validate(runtime.submitted[0].data)
    assert updated.session == enriched


@pytest.mark.anyio
async def test_im_session_lifecycle_submits_canonical_backend_commands() -> None:
    runtime = _Runtime()
    use_cases = GatewaySessionUseCases(runtime)

    await use_cases.register(_session(), operation_id=OperationId("op-1"))
    runtime.state = instance_rows(
        settings=build_empty_instance_state().settings,
        gateways=InstanceGatewayState(sessions=(_session(),)),
    )
    await use_cases.remove(
        GatewaySessionId("email:main"), operation_id=OperationId("op-2")
    )

    assert [command.name for command in runtime.submitted] == [
        REGISTER_GATEWAY_SESSION,
        REMOVE_GATEWAY_SESSION,
    ]
    registered = RegisterGatewaySession.model_validate(runtime.submitted[0].data)
    assert registered.session == _session()


@pytest.mark.anyio
async def test_im_session_lifecycle_is_idempotent_from_actor_state() -> None:
    runtime = _Runtime(
        state=instance_rows(
            settings=build_empty_instance_state().settings,
            gateways=InstanceGatewayState(sessions=(_session(),)),
        )
    )
    use_cases = GatewaySessionUseCases(runtime)

    await use_cases.register(_session(), operation_id=OperationId("op-1"))
    await use_cases.remove(
        GatewaySessionId("missing"), operation_id=OperationId("op-2")
    )

    assert runtime.submitted == []
    assert use_cases.sessions(platform="email", connection_name="main") == (_session(),)


@pytest.mark.anyio
async def test_im_session_conflicting_identity_is_rejected_without_mutation() -> None:
    existing = _session()
    runtime = _Runtime(
        state=instance_rows(
            settings=build_empty_instance_state().settings,
            gateways=InstanceGatewayState(sessions=(existing,)),
        )
    )
    conflicting = existing.model_copy(update={"platform": "telegram"})

    with pytest.raises(ValueError, match="identity conflicts"):
        await GatewaySessionUseCases(runtime).register(
            conflicting,
            operation_id=OperationId("op-conflict"),
        )

    assert runtime.submitted == []
