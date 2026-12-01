"""Native gateway registry and protocol component contracts; no Host startup."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.instance_state import build_empty_instance_state
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.endpoint import (
    im_session_endpoint_id,
)
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewaySession,
    GatewaySessionId,
    IMEvent,
    gateway_profile_id,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.gateway_ingress_use_cases import (
    normalize_im_event,
)
from perdura.app.gateway_session_use_cases import GatewaySessionUseCases
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.gateways import (
    GATEWAY_SESSION_REGISTERED,
    GatewaySessionRegistered,
    InstanceGatewayState,
    RegisterGatewayProfile,
    RegisterGatewaySession,
    RemoveGatewaySession,
    UpdateGatewaySession,
    decide_register_gateway_profile,
    decide_register_gateway_session,
    decide_remove_gateway_session,
    decide_update_gateway_session,
    reduce_gateway_message,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)
from pydantic import BaseModel

_PLATFORM = "telegram"
_CHAT = "chat-9"


def _profile(connection: str) -> GatewayProfile:
    return GatewayProfile(
        profile_id=gateway_profile_id(IMProfileOwner.instance(), _PLATFORM, connection),
        owner=IMProfileOwner.instance(),
        platform=_PLATFORM,
        connection_name=connection,
    )


def _session(
    connection: str,
    chat: str = _CHAT,
    *,
    title: str = "",
    display_name: str = "",
) -> GatewaySession:
    return GatewaySession(
        session_id=GatewaySessionId(
            str(im_session_endpoint_id(_PLATFORM, connection, chat))
        ),
        profile_id=_profile(connection).profile_id,
        platform=_PLATFORM,
        connection_name=connection,
        title=title,
        display_name=display_name,
    )


def _receipt(message_id: str) -> AppendReceipt:
    return AppendReceipt(
        first_position=LogPosition(1),
        last_position=LogPosition(1),
        message_ids=(MessageId(message_id),),
    )


def _runtime_message(
    message_id: str, name: MessageName, payload: BaseModel, at: float
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("recovered-gateway-session"),
            ),
            at=OccurredAt(at),
        ),
        data=payload,
    )


@dataclass
class _InstanceRuntime:
    """BackendGatewayCommandAccess backed by the real instance gateway authority."""

    instance_state: InstanceState = field(default_factory=build_empty_instance_state)
    committed: list[Message] = field(default_factory=list)

    @property
    def state(self) -> InstanceState:
        return self.instance_state

    def command_time(self) -> OccurredAt:
        return OccurredAt(5.0)

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    async def submit_instance(self, command: Command) -> AppendReceipt:
        data = command.data
        gateways = self.instance_state.gateways
        if isinstance(data, RegisterGatewayProfile):
            message = decide_register_gateway_profile(data, gateways)
        elif isinstance(data, RegisterGatewaySession):
            message = decide_register_gateway_session(data, gateways)
        elif isinstance(data, RemoveGatewaySession):
            message = decide_remove_gateway_session(data, gateways)
        elif isinstance(data, UpdateGatewaySession):
            message = decide_update_gateway_session(data, gateways)
        else:
            raise AssertionError(f"unexpected instance command; name={command.name!r}")
        self.committed.append(message)
        self.instance_state = self.instance_state.model_copy(
            update={"gateways": reduce_gateway_message(gateways, message)}
        )
        return _receipt(str(message.meta.id))


@pytest.mark.anyio
async def test_session_identity_is_scoped_by_provider_profile_and_connection() -> None:
    runtime = _InstanceRuntime()
    sessions = GatewaySessionUseCases(runtime)
    await sessions.register_profile(
        _profile("main"), operation_id=OperationId("op-profile-main")
    )
    await sessions.register_profile(
        _profile("backup"), operation_id=OperationId("op-profile-backup")
    )

    await sessions.register(_session("main"), operation_id=OperationId("op-main"))
    await sessions.register(_session("backup"), operation_id=OperationId("op-backup"))

    assert {str(item.session_id) for item in sessions.sessions()} == {
        f"im:{_PLATFORM}:main:{_CHAT}",
        f"im:{_PLATFORM}:backup:{_CHAT}",
    }
    scoped = sessions.sessions(platform=_PLATFORM, connection_name="backup")
    assert tuple(item.connection_name for item in scoped) == ("backup",)
    assert scoped[0].profile_id == _profile("backup").profile_id


@pytest.mark.anyio
async def test_discovery_is_idempotent_and_removal_spares_other_connections() -> None:
    runtime = _InstanceRuntime()
    sessions = GatewaySessionUseCases(runtime)
    for connection in ("main", "backup"):
        await sessions.register_profile(
            _profile(connection), operation_id=OperationId(f"op-profile-{connection}")
        )
        await sessions.register(
            _session(connection), operation_id=OperationId(f"op-{connection}")
        )
    committed_before = len(runtime.committed)

    await sessions.register(_session("main"), operation_id=OperationId("op-main-again"))
    assert len(runtime.committed) == committed_before

    await sessions.remove(
        _session("main").session_id, operation_id=OperationId("op-prune-main")
    )

    assert tuple(str(item.session_id) for item in sessions.sessions()) == (
        f"im:{_PLATFORM}:backup:{_CHAT}",
    )


def test_persisted_session_state_separates_transport_from_attachment_ownership() -> (
    None
):
    assert set(GatewaySession.model_fields) == {
        "session_id",
        "profile_id",
        "platform",
        "connection_name",
        "title",
        "display_name",
    }
    with pytest.raises(ValueError, match="owner_context_id"):
        GatewaySession.model_validate(
            {
                "session_id": "im:telegram:main:chat-9",
                "profile_id": "telegram:main",
                "platform": "telegram",
                "connection_name": "main",
                "owner_context_id": "context-1",
            }
        )
    with pytest.raises(ValueError, match="delivery_state"):
        GatewaySession.model_validate(
            {
                "session_id": "im:telegram:main:chat-9",
                "profile_id": "telegram:main",
                "platform": "telegram",
                "connection_name": "main",
                "delivery_state": "delivered",
            }
        )
    session = _session(
        "main",
        title="Project Alpha",
        display_name="Alice Chen",
    )
    replayed = reduce_gateway_message(
        InstanceGatewayState(profiles=(_profile("main"),)),
        _runtime_message(
            "session-registered-1",
            GATEWAY_SESSION_REGISTERED,
            GatewaySessionRegistered(session=session),
            1.0,
        ),
    )
    assert replayed.sessions == (session,)


def test_dedup_identity_prefers_explicit_provider_ids_and_is_payload_stable() -> None:
    profile = _profile("main")
    base = IMEvent(
        chat_id=_CHAT,
        sender_id="user-1",
        sender_name="User",
        text="hello",
        message_id="provider-message",
        dedup_key="provider-dedup",
        event_id="provider-event",
        raw={},
    )
    at = OccurredAt(3.0)

    explicit = normalize_im_event(profile, base, occurred_at=at).idempotency_key
    without_event_id = normalize_im_event(
        profile, base.model_copy(update={"event_id": ""}), occurred_at=at
    ).idempotency_key
    without_dedup_key = normalize_im_event(
        profile,
        base.model_copy(update={"event_id": "", "dedup_key": ""}),
        occurred_at=at,
    ).idempotency_key
    equivalent_payload = normalize_im_event(
        profile,
        base.model_copy(update={"sender_name": "Renamed", "timestamp_ms": 999}),
        occurred_at=OccurredAt(99.0),
    ).idempotency_key

    assert explicit == equivalent_payload
    assert explicit != without_event_id
    assert without_event_id != without_dedup_key
    with pytest.raises(ValueError, match="event_id, dedup_key, or message_id"):
        normalize_im_event(
            profile,
            base.model_copy(update={"event_id": "", "dedup_key": "", "message_id": ""}),
            occurred_at=at,
        )
