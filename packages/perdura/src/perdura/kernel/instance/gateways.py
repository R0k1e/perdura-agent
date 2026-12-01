"""Instance-owned gateway and Email lifecycle authority."""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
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
from perdura.kernel.instance.state_collection import remove, upsert
from perdura.primitive.identities import (
    CommandName,
    EmailConnectionId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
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


def decide_register_gateway_profile(
    c: RegisterGatewayProfile, s: InstanceGatewayState
) -> Message:
    previous = s.profile(c.profile.profile_id)
    if previous is not None and (
        not previous.retired
        or previous.owner != c.profile.owner
        or previous.platform != c.profile.platform
        or previous.connection_name != c.profile.connection_name
    ):
        raise ValueError(
            f"gateway profile identity must be unique; profile_id={c.profile.profile_id!r}"
        )
    return _message(
        GATEWAY_PROFILE_REGISTERED,
        c.message_id,
        c.occurred_at,
        GatewayProfileRegistered(profile=c.profile),
    )


def decide_remove_gateway_profile(
    c: RemoveGatewayProfile, s: InstanceGatewayState
) -> Message:
    if s.profile(c.profile_id) is None:
        raise ValueError(f"gateway profile must exist; profile_id={c.profile_id!r}")
    if any(x.profile_id == c.profile_id for x in s.sessions):
        raise ValueError(
            f"gateway profile has live sessions; profile_id={c.profile_id!r}"
        )
    return _message(
        GATEWAY_PROFILE_REMOVED,
        c.message_id,
        c.occurred_at,
        GatewayProfileRemoved(profile_id=c.profile_id),
    )


def decide_register_gateway_session(
    c: RegisterGatewaySession, s: InstanceGatewayState
) -> Message:
    if s.profile(c.session.profile_id) is None:
        raise ValueError(
            f"gateway session requires profile; profile_id={c.session.profile_id!r}"
        )
    if s.session(c.session.session_id):
        raise ValueError(
            f"gateway session requires unique identity; session_id={c.session.session_id!r}"
        )
    return _message(
        GATEWAY_SESSION_REGISTERED,
        c.message_id,
        c.occurred_at,
        GatewaySessionRegistered(session=c.session),
    )


def decide_remove_gateway_session(
    c: RemoveGatewaySession, s: InstanceGatewayState
) -> Message:
    if s.session(c.session_id) is None:
        raise ValueError(f"gateway session must exist; session_id={c.session_id!r}")
    return _message(
        GATEWAY_SESSION_REMOVED,
        c.message_id,
        c.occurred_at,
        GatewaySessionRemoved(session_id=c.session_id),
    )


def decide_update_gateway_session(
    c: UpdateGatewaySession, s: InstanceGatewayState
) -> Message:
    existing = s.session(c.session.session_id)
    if existing is None:
        raise ValueError(
            "gateway session update requires existing session; "
            f"session_id={c.session.session_id!r}"
        )
    if (
        existing.profile_id != c.session.profile_id
        or existing.platform != c.session.platform
        or existing.connection_name != c.session.connection_name
    ):
        raise ValueError(
            "gateway session update cannot change route identity; "
            f"session_id={c.session.session_id!r}"
        )
    return _message(
        GATEWAY_SESSION_UPDATED,
        c.message_id,
        c.occurred_at,
        GatewaySessionUpdated(session=c.session),
    )


def decide_register_email_connection(
    c: RegisterEmailConnection, s: InstanceGatewayState
) -> Message:
    if s.email_connection(c.connection.connection_id):
        raise ValueError(
            f"email connection identity must be unique; connection_id={c.connection.connection_id!r}"
        )
    return _message(
        EMAIL_CONNECTION_REGISTERED,
        c.message_id,
        c.occurred_at,
        EmailConnectionRegistered(connection=c.connection),
    )


def decide_remove_email_connection(
    c: RemoveEmailConnection, s: InstanceGatewayState
) -> Message:
    if s.email_connection(c.connection_id) is None:
        raise ValueError(
            f"email connection must exist; connection_id={c.connection_id!r}"
        )
    return _message(
        EMAIL_CONNECTION_REMOVED,
        c.message_id,
        c.occurred_at,
        EmailConnectionRemoved(connection_id=c.connection_id),
    )


def decide_set_email_binding(c: SetEmailBinding, s: InstanceGatewayState) -> Message:
    connection = s.email_connection(c.binding.connection_id)
    if connection is None:
        raise ValueError(
            f"email binding requires connection; connection_id={c.binding.connection_id!r}"
        )
    if c.binding.owner_context_id != connection.execution.context_id:
        raise ValueError("Email binding must belong to the connection's Context")
    return _message(
        EMAIL_BINDING_SET,
        c.message_id,
        c.occurred_at,
        EmailBindingSet(binding=c.binding),
    )


def decide_remove_email_binding(
    c: RemoveEmailBinding, s: InstanceGatewayState
) -> Message:
    if s.email_binding(c.binding_id) is None:
        raise ValueError(f"email binding must exist; binding_id={c.binding_id!r}")
    return _message(
        EMAIL_BINDING_REMOVED,
        c.message_id,
        c.occurred_at,
        EmailBindingRemoved(binding_id=c.binding_id),
    )


def decide_mark_gateway_profile_runtime_failed(
    c: MarkGatewayProfileRuntimeFailed, s: InstanceGatewayState
) -> Message:
    profile = s.profile(c.failure.profile_id)
    if profile is None:
        raise ValueError(
            "gateway runtime failure requires committed profile; "
            f"profile_id={c.failure.profile_id!r}"
        )
    if (
        profile.platform != c.failure.platform
        or profile.connection_name != c.failure.connection_name
    ):
        raise ValueError(
            "gateway runtime failure profile metadata must match committed profile; "
            f"profile_id={c.failure.profile_id!r}"
        )
    return _message(
        GATEWAY_PROFILE_RUNTIME_FAILED,
        c.message_id,
        c.occurred_at,
        GatewayProfileRuntimeFailed(failure=c.failure),
    )


def decide_mark_gateway_profile_runtime_ready(
    c: MarkGatewayProfileRuntimeReady, s: InstanceGatewayState
) -> Message:
    profile = s.profile(c.runtime.profile_id)
    if profile is None:
        raise ValueError(
            "gateway runtime readiness requires committed profile; "
            f"profile_id={c.runtime.profile_id!r}"
        )
    if (
        profile.platform != c.runtime.platform
        or profile.connection_name != c.runtime.connection_name
    ):
        raise ValueError(
            "gateway runtime readiness metadata must match committed profile; "
            f"profile_id={c.runtime.profile_id!r}"
        )
    return _message(
        GATEWAY_PROFILE_RUNTIME_READY,
        c.message_id,
        c.occurred_at,
        GatewayProfileRuntimeReadyRecorded(runtime=c.runtime),
    )


def decide_mark_gateway_profile_runtime_stopped(
    c: MarkGatewayProfileRuntimeStopped, s: InstanceGatewayState
) -> Message:
    profile = s.profile(c.stopped.profile_id)
    if profile is None:
        raise ValueError(
            "gateway runtime stop requires committed profile; "
            f"profile_id={c.stopped.profile_id!r}"
        )
    if (
        profile.platform != c.stopped.platform
        or profile.connection_name != c.stopped.connection_name
    ):
        raise ValueError(
            "gateway runtime stop profile metadata must match committed profile; "
            f"profile_id={c.stopped.profile_id!r}"
        )
    return _message(
        GATEWAY_PROFILE_RUNTIME_STOPPED,
        c.message_id,
        c.occurred_at,
        GatewayProfileRuntimeStoppedRecorded(stopped=c.stopped),
    )


def reduce_gateway_message(s: InstanceGatewayState, m: Message) -> InstanceGatewayState:
    profiles, sessions = s.profiles, s.sessions
    connections, bindings = s.email_connections, s.email_bindings
    runtime_failures = s.runtime_failures
    runtime_ready = s.runtime_ready
    im_discoveries = s.im_discoveries
    if m.meta.name == GATEWAY_PROFILE_REGISTERED:
        profiles = upsert(
            profiles,
            GatewayProfileRegistered.model_validate(m.data).profile,
            "profile_id",
        )
    elif m.meta.name == GATEWAY_PROFILE_REMOVED:
        # A runtime fact describes one Profile, so it cannot outlive it.
        removed_profile_id = GatewayProfileRemoved.model_validate(m.data).profile_id
        profiles = tuple(
            profile.model_copy(update={"retired": True})
            if profile.profile_id == removed_profile_id
            else profile
            for profile in profiles
        )
        runtime_failures = remove(runtime_failures, "profile_id", removed_profile_id)
        runtime_ready = remove(runtime_ready, "profile_id", removed_profile_id)
        im_discoveries = tuple(
            record
            for record in im_discoveries
            if record.header.profile_id != removed_profile_id
        )
    elif m.meta.name == GATEWAY_SESSION_REGISTERED:
        sessions = upsert(
            sessions,
            GatewaySessionRegistered.model_validate(m.data).session,
            "session_id",
        )
    elif m.meta.name == GATEWAY_SESSION_UPDATED:
        sessions = upsert(
            sessions,
            GatewaySessionUpdated.model_validate(m.data).session,
            "session_id",
        )
    elif m.meta.name == GATEWAY_SESSION_REMOVED:
        sessions = remove(
            sessions,
            "session_id",
            GatewaySessionRemoved.model_validate(m.data).session_id,
        )
    elif m.meta.name == EMAIL_CONNECTION_REGISTERED:
        connections = upsert(
            connections,
            EmailConnectionRegistered.model_validate(m.data).connection,
            "connection_id",
        )
    elif m.meta.name == EMAIL_CONNECTION_REMOVED:
        connections = remove(
            connections,
            "connection_id",
            EmailConnectionRemoved.model_validate(m.data).connection_id,
        )
        removed_id = EmailConnectionRemoved.model_validate(m.data).connection_id
        bindings = tuple(item for item in bindings if item.connection_id != removed_id)
    elif m.meta.name == EMAIL_BINDING_SET:
        bindings = upsert(
            bindings, EmailBindingSet.model_validate(m.data).binding, "binding_id"
        )
    elif m.meta.name == EMAIL_BINDING_REMOVED:
        bindings = remove(
            bindings,
            "binding_id",
            EmailBindingRemoved.model_validate(m.data).binding_id,
        )
    elif m.meta.name == GATEWAY_PROFILE_RUNTIME_FAILED:
        failure = GatewayProfileRuntimeFailed.model_validate(m.data).failure
        runtime_failures = upsert(
            runtime_failures,
            failure,
            "profile_id",
        )
        runtime_ready = remove(runtime_ready, "profile_id", failure.profile_id)
    elif m.meta.name == GATEWAY_PROFILE_RUNTIME_READY:
        ready = GatewayProfileRuntimeReadyRecorded.model_validate(m.data).runtime
        runtime_ready = upsert(runtime_ready, ready, "profile_id")
        runtime_failures = remove(runtime_failures, "profile_id", ready.profile_id)
    elif m.meta.name == GATEWAY_PROFILE_RUNTIME_STOPPED:
        stopped = GatewayProfileRuntimeStoppedRecorded.model_validate(m.data).stopped
        runtime_ready = remove(runtime_ready, "profile_id", stopped.profile_id)
    else:
        raise ValueError(
            f"reduce_gateway_message: unexpected Message; message_id={m.meta.id!r} name={m.meta.name!r}"
        )
    return InstanceGatewayState(
        profiles=profiles,
        sessions=sessions,
        email_connections=connections,
        email_bindings=bindings,
        runtime_failures=runtime_failures,
        runtime_ready=runtime_ready,
        im_discoveries=im_discoveries,
    )


def _message(
    name: MessageName, message_id: MessageId, at: OccurredAt, payload: BaseModel
) -> Message:
    return Message(
        meta=MessageMeta(
            id=message_id,
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:backend"),
            ),
            at=at,
            caused_by=None,
        ),
        data=payload,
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
    "decide_mark_gateway_profile_runtime_failed",
    "decide_mark_gateway_profile_runtime_ready",
    "decide_mark_gateway_profile_runtime_stopped",
    "decide_register_email_connection",
    "decide_register_gateway_profile",
    "decide_register_gateway_session",
    "decide_remove_email_binding",
    "decide_remove_email_connection",
    "decide_remove_gateway_profile",
    "decide_remove_gateway_session",
    "decide_set_email_binding",
    "decide_update_gateway_session",
    "reduce_gateway_message",
]
