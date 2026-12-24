"""Instance-owned gateway and Email lifecycle authority."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from perdura.kernel.instance.rows import InstanceTransaction

from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.email import EmailBinding, EmailBindingId, EmailConnection
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewayProfileId,
    GatewaySession,
    GatewaySessionId,
)
from perdura.abi.plugin.gateway_profile_generation import (
    GatewayProfileRuntimeFailure,
    GatewayProfileRuntimeReady,
    GatewayProfileRuntimeStopped,
)
from perdura.kernel.instance.gateway_profile_generations import (
    GATEWAY_PROFILE_RUNTIME_FAILED,
    GATEWAY_PROFILE_RUNTIME_READY,
    GATEWAY_PROFILE_RUNTIME_STOPPED,
    GatewayProfileRuntimeFailed,
    GatewayProfileRuntimeReadyRecorded,
    GatewayProfileRuntimeStoppedRecorded,
    MarkGatewayProfileRuntimeFailed,
    MarkGatewayProfileRuntimeReady,
    MarkGatewayProfileRuntimeStopped,
)
from perdura.kernel.instance.im_discovery_models import (
    IMDiscoveryRecord,
    validate_im_discovery_records,
)
from perdura.primitive.identities import (
    CommandName,
    EmailConnectionId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict, model_validator

REGISTER_GATEWAY_PROFILE = CommandName("gateway.register_profile")
REMOVE_GATEWAY_PROFILE = CommandName("gateway.remove_profile")
REGISTER_GATEWAY_SESSION = CommandName("gateway.register_session")
UPDATE_GATEWAY_SESSION = CommandName("gateway.update_session")
REMOVE_GATEWAY_SESSION = CommandName("gateway.remove_session")
REGISTER_EMAIL_CONNECTION = CommandName("email.register_connection")
REMOVE_EMAIL_CONNECTION = CommandName("email.remove_connection")
SET_EMAIL_BINDING = CommandName("email.set_binding")
REMOVE_EMAIL_BINDING = CommandName("email.remove_binding")
GATEWAY_PROFILE_REGISTERED = parse_message_name("gateway.profile_registered")
GATEWAY_PROFILE_REMOVED = parse_message_name("gateway.profile_removed")
GATEWAY_SESSION_REGISTERED = parse_message_name("gateway.session_registered")
GATEWAY_SESSION_UPDATED = parse_message_name("gateway.session_updated")
GATEWAY_SESSION_REMOVED = parse_message_name("gateway.session_removed")
EMAIL_CONNECTION_REGISTERED = parse_message_name("email.connection_registered")
EMAIL_CONNECTION_REMOVED = parse_message_name("email.connection_removed")
EMAIL_BINDING_SET = parse_message_name("email.binding_set")
EMAIL_BINDING_REMOVED = parse_message_name("email.binding_removed")


class InstanceGatewayState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    profiles: tuple[GatewayProfile, ...] = ()
    sessions: tuple[GatewaySession, ...] = ()
    email_connections: tuple[EmailConnection, ...] = ()
    email_bindings: tuple[EmailBinding, ...] = ()
    runtime_failures: tuple[GatewayProfileRuntimeFailure, ...] = ()
    runtime_ready: tuple[GatewayProfileRuntimeReady, ...] = ()
    im_discoveries: tuple[IMDiscoveryRecord, ...] = ()

    @model_validator(mode="after")
    def _validate_im_discoveries(self) -> InstanceGatewayState:
        validate_im_discovery_records(self.im_discoveries)
        return self

    def profile(self, identity: GatewayProfileId) -> GatewayProfile | None:
        return next(
            (item for item in self.profiles if item.profile_id == identity), None
        )

    def session(self, identity: GatewaySessionId) -> GatewaySession | None:
        return next(
            (item for item in self.sessions if item.session_id == identity), None
        )

    def email_connection(self, identity: EmailConnectionId) -> EmailConnection | None:
        return next(
            (item for item in self.email_connections if item.connection_id == identity),
            None,
        )

    def email_binding(self, identity: EmailBindingId) -> EmailBinding | None:
        return next(
            (item for item in self.email_bindings if item.binding_id == identity), None
        )

    def runtime_failure(
        self, identity: GatewayProfileId
    ) -> GatewayProfileRuntimeFailure | None:
        return next(
            (item for item in self.runtime_failures if item.profile_id == identity),
            None,
        )

    def ready_runtime(
        self, identity: GatewayProfileId
    ) -> GatewayProfileRuntimeReady | None:
        return next(
            (item for item in self.runtime_ready if item.profile_id == identity),
            None,
        )


class RegisterGatewayProfile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    profile: GatewayProfile
    message_id: MessageId
    occurred_at: OccurredAt


class RemoveGatewayProfile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    profile_id: GatewayProfileId
    message_id: MessageId
    occurred_at: OccurredAt


class RegisterGatewaySession(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    session: GatewaySession
    message_id: MessageId
    occurred_at: OccurredAt


class UpdateGatewaySession(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    session: GatewaySession
    message_id: MessageId
    occurred_at: OccurredAt


class RemoveGatewaySession(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    session_id: GatewaySessionId
    message_id: MessageId
    occurred_at: OccurredAt


class RegisterEmailConnection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    connection: EmailConnection
    message_id: MessageId
    occurred_at: OccurredAt


class RemoveEmailConnection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    connection_id: EmailConnectionId
    message_id: MessageId
    occurred_at: OccurredAt


class SetEmailBinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    binding: EmailBinding
    message_id: MessageId
    occurred_at: OccurredAt


class RemoveEmailBinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    binding_id: EmailBindingId
    message_id: MessageId
    occurred_at: OccurredAt


class GatewayProfileRegistered(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    profile: GatewayProfile


class GatewayProfileRemoved(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    profile_id: GatewayProfileId


class GatewaySessionRegistered(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    session: GatewaySession


class GatewaySessionUpdated(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    session: GatewaySession


class GatewaySessionRemoved(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    session_id: GatewaySessionId


class EmailConnectionRegistered(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    connection: EmailConnection


class EmailConnectionRemoved(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    connection_id: EmailConnectionId


class EmailBindingSet(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    binding: EmailBinding


class EmailBindingRemoved(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    binding_id: EmailBindingId


def register_gateway_profile(
    tx: InstanceTransaction, data: RegisterGatewayProfile
) -> None:
    previous = tx.rows.gateways.profile(data.profile.profile_id)
    if previous is not None and (
        not previous.retired
        or previous.owner != data.profile.owner
        or previous.platform != data.profile.platform
        or previous.connection_name != data.profile.connection_name
    ):
        raise ValueError(
            f"gateway profile identity must be unique; profile_id={data.profile.profile_id!r}"
        )
    tx.put(data.profile)
    tx.fact(GATEWAY_PROFILE_REGISTERED, GatewayProfileRegistered(profile=data.profile))


def remove_gateway_profile(tx: InstanceTransaction, data: RemoveGatewayProfile) -> None:
    gateways = tx.rows.gateways
    profile = gateways.profile(data.profile_id)
    if profile is None:
        raise ValueError(f"gateway profile must exist; profile_id={data.profile_id!r}")
    if any(item.profile_id == data.profile_id for item in gateways.sessions):
        raise ValueError(
            f"gateway profile has live sessions; profile_id={data.profile_id!r}"
        )
    tx.put(profile.model_copy(update={"retired": True}))
    # A runtime fact and a discovery describe one Profile, so neither outlives it.
    tx.delete(
        gateways.runtime_failure(data.profile_id),
        gateways.ready_runtime(data.profile_id),
        *(
            record
            for record in gateways.im_discoveries
            if record.header.profile_id == data.profile_id
        ),
    )
    tx.fact(GATEWAY_PROFILE_REMOVED, GatewayProfileRemoved(profile_id=data.profile_id))


def register_gateway_session(
    tx: InstanceTransaction, data: RegisterGatewaySession
) -> None:
    session = data.session
    if tx.rows.gateways.profile(session.profile_id) is None:
        raise ValueError(
            f"gateway session requires profile; profile_id={session.profile_id!r}"
        )
    if tx.rows.gateways.session(session.session_id) is not None:
        raise ValueError(
            f"gateway session requires unique identity; session_id={session.session_id!r}"
        )
    tx.put(session)
    tx.fact(GATEWAY_SESSION_REGISTERED, GatewaySessionRegistered(session=session))


def update_gateway_session(tx: InstanceTransaction, data: UpdateGatewaySession) -> None:
    session = data.session
    existing = tx.rows.gateways.session(session.session_id)
    if existing is None:
        raise ValueError(
            "gateway session update requires existing session; "
            f"session_id={session.session_id!r}"
        )
    if (existing.profile_id, existing.platform, existing.connection_name) != (
        session.profile_id,
        session.platform,
        session.connection_name,
    ):
        raise ValueError(
            "gateway session update cannot change route identity; "
            f"session_id={session.session_id!r}"
        )
    tx.put(session)
    tx.fact(GATEWAY_SESSION_UPDATED, GatewaySessionUpdated(session=session))


def remove_gateway_session(tx: InstanceTransaction, data: RemoveGatewaySession) -> None:
    session = tx.rows.gateways.session(data.session_id)
    if session is None:
        raise ValueError(f"gateway session must exist; session_id={data.session_id!r}")
    tx.delete(session)
    tx.fact(GATEWAY_SESSION_REMOVED, GatewaySessionRemoved(session_id=data.session_id))


def register_email_connection(
    tx: InstanceTransaction, data: RegisterEmailConnection
) -> None:
    connection = data.connection
    if tx.rows.gateways.email_connection(connection.connection_id) is not None:
        raise ValueError(
            "email connection identity must be unique; "
            f"connection_id={connection.connection_id!r}"
        )
    tx.put(connection)
    tx.fact(
        EMAIL_CONNECTION_REGISTERED, EmailConnectionRegistered(connection=connection)
    )


def remove_email_connection(
    tx: InstanceTransaction, data: RemoveEmailConnection
) -> None:
    gateways = tx.rows.gateways
    connection = gateways.email_connection(data.connection_id)
    if connection is None:
        raise ValueError(
            f"email connection must exist; connection_id={data.connection_id!r}"
        )
    if any(
        item.connection_id == data.connection_id for item in gateways.email_bindings
    ):
        raise ValueError(
            f"email connection has live bindings; connection_id={data.connection_id!r}"
        )
    tx.delete(connection)
    tx.fact(
        EMAIL_CONNECTION_REMOVED,
        EmailConnectionRemoved(connection_id=data.connection_id),
    )


def set_email_binding(tx: InstanceTransaction, data: SetEmailBinding) -> None:
    binding = data.binding
    connection = tx.rows.gateways.email_connection(binding.connection_id)
    if connection is None:
        raise ValueError(
            f"email binding requires connection; connection_id={binding.connection_id!r}"
        )
    if binding.owner_context_id != connection.execution.context_id:
        raise ValueError("Email binding must belong to the connection's Context")
    tx.put(binding)
    tx.fact(EMAIL_BINDING_SET, EmailBindingSet(binding=binding))


def remove_email_binding(tx: InstanceTransaction, data: RemoveEmailBinding) -> None:
    binding = tx.rows.gateways.email_binding(data.binding_id)
    if binding is None:
        raise ValueError(f"email binding must exist; binding_id={data.binding_id!r}")
    tx.delete(binding)
    tx.fact(EMAIL_BINDING_REMOVED, EmailBindingRemoved(binding_id=data.binding_id))


def _require_runtime_profile(
    tx: InstanceTransaction,
    reported: GatewayProfileRuntimeFailure
    | GatewayProfileRuntimeReady
    | GatewayProfileRuntimeStopped,
) -> None:
    profile = tx.rows.gateways.profile(reported.profile_id)
    if profile is None or (profile.platform, profile.connection_name) != (
        reported.platform,
        reported.connection_name,
    ):
        raise ValueError(
            "a gateway runtime report requires its committed profile; "
            f"profile_id={reported.profile_id!r}"
        )


def mark_gateway_profile_runtime_failed(
    tx: InstanceTransaction, data: MarkGatewayProfileRuntimeFailed
) -> None:
    failure = data.failure
    _require_runtime_profile(tx, failure)
    gateways = tx.rows.gateways
    known = gateways.runtime_failure(failure.profile_id)
    if known is not None and known.generation_id == failure.generation_id:
        raise ValueError(
            "gateway runtime failure of this generation is already recorded; "
            f"profile_id={failure.profile_id!r}"
        )
    tx.put(failure)
    tx.delete(gateways.ready_runtime(failure.profile_id))
    tx.fact(
        GATEWAY_PROFILE_RUNTIME_FAILED, GatewayProfileRuntimeFailed(failure=failure)
    )


def mark_gateway_profile_runtime_ready(
    tx: InstanceTransaction, data: MarkGatewayProfileRuntimeReady
) -> None:
    ready = data.runtime
    _require_runtime_profile(tx, ready)
    gateways = tx.rows.gateways
    known = gateways.ready_runtime(ready.profile_id)
    if known is not None and known.generation_id == ready.generation_id:
        raise ValueError(
            "gateway runtime readiness of this generation is already recorded; "
            f"profile_id={ready.profile_id!r}"
        )
    tx.put(ready)
    tx.delete(gateways.runtime_failure(ready.profile_id))
    tx.fact(
        GATEWAY_PROFILE_RUNTIME_READY,
        GatewayProfileRuntimeReadyRecorded(runtime=ready),
    )


def mark_gateway_profile_runtime_stopped(
    tx: InstanceTransaction, data: MarkGatewayProfileRuntimeStopped
) -> None:
    """Only the generation that currently holds readiness may end it.

    A late stop from a superseded generation must not retract the readiness a
    newer generation established.
    """

    stopped = data.stopped
    _require_runtime_profile(tx, stopped)
    held = tx.rows.gateways.ready_runtime(stopped.profile_id)
    if held is None or held.generation_id != stopped.generation_id:
        raise ValueError(
            "gateway runtime stop names a generation that holds no readiness; "
            f"profile_id={stopped.profile_id!r}"
        )
    tx.delete(held)
    tx.fact(
        GATEWAY_PROFILE_RUNTIME_STOPPED,
        GatewayProfileRuntimeStoppedRecorded(stopped=stopped),
    )


__all__ = [
    "EMAIL_BINDING_REMOVED",
    "EMAIL_BINDING_SET",
    "EMAIL_CONNECTION_REGISTERED",
    "EMAIL_CONNECTION_REMOVED",
    "GATEWAY_PROFILE_REGISTERED",
    "GATEWAY_PROFILE_REMOVED",
    "GATEWAY_SESSION_REGISTERED",
    "GATEWAY_SESSION_REMOVED",
    "GATEWAY_SESSION_UPDATED",
    "REGISTER_EMAIL_CONNECTION",
    "REGISTER_GATEWAY_PROFILE",
    "REGISTER_GATEWAY_SESSION",
    "REMOVE_EMAIL_BINDING",
    "REMOVE_EMAIL_CONNECTION",
    "REMOVE_GATEWAY_PROFILE",
    "REMOVE_GATEWAY_SESSION",
    "SET_EMAIL_BINDING",
    "UPDATE_GATEWAY_SESSION",
    "EmailBindingRemoved",
    "EmailBindingSet",
    "EmailConnectionRegistered",
    "EmailConnectionRemoved",
    "GatewayProfileRegistered",
    "GatewayProfileRemoved",
    "GatewaySessionRegistered",
    "GatewaySessionRemoved",
    "GatewaySessionUpdated",
    "InstanceGatewayState",
    "RegisterEmailConnection",
    "RegisterGatewayProfile",
    "RegisterGatewaySession",
    "RemoveEmailBinding",
    "RemoveEmailConnection",
    "RemoveGatewayProfile",
    "RemoveGatewaySession",
    "SetEmailBinding",
    "UpdateGatewaySession",
    "mark_gateway_profile_runtime_failed",
    "mark_gateway_profile_runtime_ready",
    "mark_gateway_profile_runtime_stopped",
    "register_email_connection",
    "register_gateway_profile",
    "register_gateway_session",
    "remove_email_binding",
    "remove_email_connection",
    "remove_gateway_profile",
    "remove_gateway_session",
    "set_email_binding",
    "update_gateway_session",
]
