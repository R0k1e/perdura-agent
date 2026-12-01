"""The gateway profile status vocabulary is closed, and production stays inside it.

`runtime_status` is an Agent-visible field. Two producers derive it — the Agent
listing and the Dashboard connection view — and this asserts that every value
either can emit is a member of the enum, and that a value outside it is refused
rather than carried.
"""

from __future__ import annotations

import pytest
from helpers.instance_state import build_empty_instance_state
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.plugin.gateway import IMProfileStatus, im_profile_status
from perdura.abi.plugin.gateway_profile_generation import (
    GatewayProfileFailureStage,
    GatewayProfileRuntimeFailure,
    GatewayProfileRuntimeReady,
    RuntimeGenerationId,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.gateway_session_use_cases import GatewaySessionUseCases
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.gateways import (
    GatewayProfile,
    GatewayProfileId,
    InstanceGatewayState,
)
from perdura.plugins.builtin.im.im import IMConfiguredProfileHandle
from perdura.primitive.identities import ContextId
from pydantic import ValidationError

_PROFILE_ID = GatewayProfileId("telegram:main")


class _Runtime:
    def __init__(self, gateways: InstanceGatewayState) -> None:
        self.state = InstanceState(
            settings=build_empty_instance_state().settings,
            gateways=gateways,
        )


def _profile() -> GatewayProfile:
    return GatewayProfile(
        profile_id=_PROFILE_ID,
        owner=IMProfileOwner.instance(),
        platform="telegram",
        connection_name="main",
    )


def _failure() -> GatewayProfileRuntimeFailure:
    return GatewayProfileRuntimeFailure(
        profile_id=_PROFILE_ID,
        platform="telegram",
        connection_name="main",
        generation_id=RuntimeGenerationId("generation-1"),
        stage=GatewayProfileFailureStage.CONNECT,
        error_type="ImportError",
        error_message="transport code is unavailable",
    )


def _ready() -> GatewayProfileRuntimeReady:
    return GatewayProfileRuntimeReady(
        profile_id=_PROFILE_ID,
        platform="telegram",
        connection_name="main",
        generation_id=RuntimeGenerationId("generation-2"),
    )


@given(
    failed=st.booleans(),
    runtime_ready=st.booleans(),
    configured=st.booleans(),
)
def test_every_input_combination_lands_inside_the_vocabulary(
    failed: bool,
    runtime_ready: bool,
    configured: bool,
) -> None:
    status = im_profile_status(
        failed=failed,
        runtime_ready=runtime_ready,
        configured=configured,
    )

    assert status in set(IMProfileStatus)
    if failed:
        assert status is IMProfileStatus.FAILED
        return
    if runtime_ready:
        assert status is IMProfileStatus.READY
        return
    assert status is (
        IMProfileStatus.CONFIGURED if configured else IMProfileStatus.INCOMPLETE
    )


@pytest.mark.parametrize(
    ("gateways", "expected"),
    [
        (
            InstanceGatewayState(
                profiles=(_profile(),), runtime_failures=(_failure(),)
            ),
            IMProfileStatus.FAILED,
        ),
        (
            InstanceGatewayState(profiles=(_profile(),), runtime_ready=(_ready(),)),
            IMProfileStatus.READY,
        ),
        (
            InstanceGatewayState(profiles=(_profile(),)),
            IMProfileStatus.CONFIGURED,
        ),
    ],
)
def test_the_agent_listing_only_emits_members_of_the_vocabulary(
    gateways: InstanceGatewayState,
    expected: IMProfileStatus,
) -> None:
    runtime = GatewaySessionUseCases(_Runtime(gateways))

    row = runtime.profile_runtime(_PROFILE_ID)

    assert row["status"] == expected.value
    handle = IMConfiguredProfileHandle(
        platform="telegram",
        name="main",
        owner_context_id=ContextId("context-1"),
        runtime_status=IMProfileStatus(str(row["status"])),
    )
    assert handle.runtime_status is expected


def test_a_status_outside_the_vocabulary_is_refused_by_the_handle() -> None:
    with pytest.raises(ValidationError):
        IMConfiguredProfileHandle(
            platform="telegram",
            name="main",
            owner_context_id=ContextId("context-1"),
            runtime_status="running",
        )
