"""Admit a Channel attachment from the caller's actual effective IM sessions.

A Step reads the sessions of its Run; code reads those of its Context.
"""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from perdura.abi.plugin.endpoint import EndpointKind, im_session_endpoint_id
from perdura.abi.plugin.gateway import GatewaySessionLifecyclePort, gateway_profile_id
from perdura.kernel.communication.models import ImEndpointDescriptor
from perdura.kernel.execution.directives import RunActivation
from perdura.primitive.identities import ContextId, RunId


@runtime_checkable
class RunGatewaySessionScope(Protocol):
    @property
    def context_id(self) -> ContextId: ...
    @property
    def run_id(self) -> RunId | None: ...


@dataclass(frozen=True)
class GatewaySessionAdmission:
    """Attach only a chat the caller's own session projection admits."""

    context_id: ContextId
    run_id: RunId | None
    sessions: GatewaySessionLifecyclePort

    def __post_init__(self) -> None:
        if not isinstance(self.sessions, RunGatewaySessionScope) or (
            self.sessions.context_id,
            self.sessions.run_id,
        ) != (self.context_id, self.run_id):
            raise PermissionError(
                "IM attachment requires its exact Run session projection"
            )

    def session_descriptor(
        self, *, platform: str, name: str, chat_id: str
    ) -> ImEndpointDescriptor:
        endpoint_id = im_session_endpoint_id(platform, name, chat_id)
        sessions = tuple(
            session
            for session in self.sessions.sessions(
                platform=platform, connection_name=name
            )
            if session.session_id == endpoint_id
            and (session.platform, session.connection_name) == (platform, name)
        )
        if len(sessions) != 1:
            raise PermissionError(
                "IM attachment requires one admitted provider session"
            )
        session = sessions[0]
        profiles = tuple(
            profile
            for profile in self.sessions.profiles()
            if profile.profile_id == session.profile_id
            and (profile.platform, profile.connection_name) == (platform, name)
            and not profile.retired
            and profile.profile_id == gateway_profile_id(profile.owner, platform, name)
        )
        if len(profiles) != 1:
            raise PermissionError("IM attachment requires its actual effective profile")
        profile = profiles[0]
        return ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform=platform,
            connection=name,
            session=chat_id,
            name=name,
            owner_context_id=self.context_id,
            profile_id=profile.profile_id,
            profile_owner=profile.owner,
        )


def run_gateway_session_admission(
    activation: RunActivation, sessions: GatewaySessionLifecyclePort
) -> GatewaySessionAdmission:
    """The admission of a Step, from the sessions of its Run."""

    invocation = activation.run.invocation
    return GatewaySessionAdmission(
        context_id=invocation.context_id, run_id=invocation.run_id, sessions=sessions
    )
