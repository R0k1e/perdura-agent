"""A Run admits only its scoped sessions and preserves actual profile ownership."""

from dataclasses import dataclass, replace

import pytest
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewaySession,
    GatewaySessionId,
    gateway_profile_id,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.infra.runtime.execution.run_gateway_session_admission import (
    GatewaySessionAdmission,
)
from perdura.primitive.identities import ContextId, RunId

_CONTEXT = ContextId("research")
_RUN = RunId("inference")


@dataclass
class ScopedSessions:
    context_id: ContextId
    run_id: RunId | None
    profile: GatewayProfile
    session: GatewaySession

    def profiles(self):
        return (self.profile,)

    def sessions(self, *, platform=None, connection_name=None):
        return (self.session,)

    def profile_runtime(self, profile_id):
        raise AssertionError("Admission cannot inspect provider runtime")

    async def remove_profile(self, profile_id, *, operation_id):
        raise AssertionError("Admission cannot remove a profile")

    async def register_profile(self, profile, *, operation_id):
        raise AssertionError("Admission cannot create a profile")

    async def register(self, session, *, operation_id):
        raise AssertionError("Admission cannot create a session")

    async def remove(self, session_id, *, operation_id):
        raise AssertionError("Admission cannot remove a session")


def fixture():
    owner = IMProfileOwner.context(ContextId("actual-ancestor-owner"))
    profile = GatewayProfile(
        profile_id=gateway_profile_id(owner, "telegram", "main"),
        owner=owner,
        platform="telegram",
        connection_name="main",
    )
    session = GatewaySession(
        session_id=GatewaySessionId(im_session_endpoint_id("telegram", "main", "room")),
        profile_id=profile.profile_id,
        platform="telegram",
        connection_name="main",
    )
    return ScopedSessions(_CONTEXT, _RUN, profile, session)


def test_attachment_preserves_actual_profile_owner_and_current_context():
    sessions = fixture()
    descriptor = GatewaySessionAdmission(_CONTEXT, _RUN, sessions).session_descriptor(
        platform="telegram", name="main", chat_id="room"
    )
    assert descriptor.owner_context_id == _CONTEXT
    assert descriptor.profile_owner == sessions.profile.owner
    assert descriptor.profile_id == sessions.profile.profile_id
    assert descriptor.session == "room"


@pytest.mark.parametrize("identity", ["context", "run"])
def test_attachment_refuses_foreign_scoped_projection(identity):
    sessions = fixture()
    foreign = (
        replace(sessions, context_id=ContextId("foreign"))
        if identity == "context"
        else replace(sessions, run_id=RunId("foreign"))
    )
    with pytest.raises(PermissionError):
        GatewaySessionAdmission(
            _CONTEXT,
            _RUN,
            foreign,
        )


@pytest.mark.parametrize("invalid", ["owner", "retired", "session", "profile"])
def test_attachment_refuses_unadmitted_or_inconsistent_profile_session(invalid):
    sessions = fixture()
    if invalid == "owner":
        sessions.profile = sessions.profile.model_copy(
            update={"owner": IMProfileOwner.context(ContextId("forged-owner"))}
        )
    elif invalid == "retired":
        sessions.profile = sessions.profile.model_copy(update={"retired": True})
    elif invalid == "session":
        sessions.session = sessions.session.model_copy(
            update={
                "session_id": GatewaySessionId(
                    im_session_endpoint_id("telegram", "main", "another-room")
                )
            }
        )
    else:
        sessions.session = sessions.session.model_copy(
            update={
                "profile_id": gateway_profile_id(
                    sessions.profile.owner, "telegram", "other"
                )
            }
        )
    with pytest.raises(PermissionError):
        GatewaySessionAdmission(
            _CONTEXT,
            _RUN,
            sessions,
        ).session_descriptor(platform="telegram", name="main", chat_id="room")


def test_code_attaches_from_the_sessions_of_its_context():
    sessions = fixture()
    context = replace(sessions, run_id=None)
    descriptor = GatewaySessionAdmission(
        context_id=context.context_id, run_id=None, sessions=context
    ).session_descriptor(platform="telegram", name="main", chat_id="room")
    assert descriptor.owner_context_id == _CONTEXT
    assert descriptor.profile_id == sessions.profile.profile_id
    with pytest.raises(PermissionError):
        GatewaySessionAdmission(
            context_id=context.context_id, run_id=None, sessions=sessions
        )
