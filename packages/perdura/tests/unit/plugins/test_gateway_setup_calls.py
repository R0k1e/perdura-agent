"""One authority names a gateway platform's onboarding entry point.

The catalog entry an operator reads, the recovery hint an unmatched profile
raises and the next-call guide an Agent sees all derive the path from here, so
they cannot drift into disagreeing about where onboarding is reached.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.plugin.gateway_setup_calls import (
    GatewaySetupMember,
    gateway_setup_begin_expression,
    gateway_setup_platform,
    gateway_setup_tool,
)
from perdura.abi.plugin.ownership import OwnerScopeKind

_PLATFORMS = st.text(
    alphabet=st.characters(min_codepoint=97, max_codepoint=122),
    min_size=1,
    max_size=12,
)


def test_the_onboarding_entry_point_is_the_documented_path() -> None:
    assert (
        gateway_setup_tool("feishu", GatewaySetupMember.BEGIN)
        == "comms.feishu.setup.begin"
    )


def test_the_begin_expression_renders_an_awaited_named_call() -> None:
    assert (
        gateway_setup_begin_expression("telegram", "main", scope=OwnerScopeKind.CONTEXT)
        == "await comms.telegram.setup.begin(name='main', scope='context', **fields)"
    )


@given(platform=_PLATFORMS, member=st.sampled_from(GatewaySetupMember))
def test_a_rendered_tool_name_reads_back_as_its_platform(
    platform: str, member: GatewaySetupMember
) -> None:
    assert gateway_setup_platform(gateway_setup_tool(platform, member)) == platform


@given(platform=_PLATFORMS, name=_PLATFORMS)
def test_the_begin_expression_always_carries_the_begin_callable(
    platform: str, name: str
) -> None:
    begin = gateway_setup_tool(platform, GatewaySetupMember.BEGIN)
    assert begin in gateway_setup_begin_expression(
        platform, name, scope=OwnerScopeKind.CONTEXT
    )


@pytest.mark.parametrize(
    "qualified_name",
    [
        "im.list_configured",
        "comms.feishu.connect",
        "comms.feishu.setup.unknown_member",
        "mail.feishu.setup.begin",
        "comms.feishu.onboarding.begin",
        "comms.feishu.setup.begin.extra",
        "",
    ],
)
def test_names_that_are_not_onboarding_callables_read_back_as_none(
    qualified_name: str,
) -> None:
    assert gateway_setup_platform(qualified_name) is None
