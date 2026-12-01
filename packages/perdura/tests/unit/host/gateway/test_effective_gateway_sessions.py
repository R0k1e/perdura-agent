"""A Context with several IM profiles sees each of their sessions once.

One owner's runtime lifecycle holds the sessions of every profile it runs, so
the effective projection must not repeat that lifecycle's sessions once per
profile: attaching a session requires exactly one admitted match.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewaySession,
    GatewaySessionId,
    gateway_profile_id,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    EffectiveGatewaySessionProjection,
    RuntimeGatewaySessionProjection,
)
from perdura.primitive.identities import ContextId, OperationId

_CONTEXT = ContextId("ctx-1")
_OWNER = IMProfileOwner.context(_CONTEXT)


def _profile(platform: str, name: str) -> GatewayProfile:
    return GatewayProfile(
        profile_id=gateway_profile_id(_OWNER, platform, name),
        owner=_OWNER,
        platform=platform,
        connection_name=name,
    )


@dataclass
class _OneOwnerSupervisor:
    """The supervisor surface the projection reads: one owner, two profiles."""

    lifecycle: RuntimeGatewaySessionProjection

    def _discovery_records(self):
        return ()

    def _effective(self, projection):
        del projection
        return tuple((profile, self.lifecycle) for profile in self.lifecycle.profiles())


async def _projection() -> tuple[EffectiveGatewaySessionProjection, GatewaySession]:
    lifecycle = RuntimeGatewaySessionProjection()
    weixin, feishu = _profile("weixin", "main"), _profile("feishu", "work")
    for profile in (weixin, feishu):
        await lifecycle.register_profile(profile, operation_id=OperationId("op"))
    session = GatewaySession(
        session_id=GatewaySessionId("im:feishu:work:oc_direct"),
        profile_id=feishu.profile_id,
        platform="feishu",
        connection_name="work",
    )
    await lifecycle.register(session, operation_id=OperationId("op"))
    projection = EffectiveGatewaySessionProjection(
        supervisor=_OneOwnerSupervisor(lifecycle),
        context_id=_CONTEXT,
        run_id=None,
        selection=(),
    )
    return projection, session


@pytest.mark.anyio
async def test_each_session_is_listed_once_beside_another_profile() -> None:
    projection, session = await _projection()

    assert projection.sessions() == (session,)
    assert projection.sessions(platform="feishu", connection_name="work") == (session,)


@pytest.mark.anyio
async def test_a_session_is_removed_by_its_identity_beside_another_profile() -> None:
    projection, session = await _projection()

    await projection.remove(session.session_id, operation_id=OperationId("op"))

    assert projection.sessions() == ()
