"""IM-SETUP-002: a provider's refresh states whether it has a challenge to restart.

``setup.refresh`` issues a new login challenge. A provider that logs in with
caller-supplied credentials has none, and the setup coordinator refuses its
sessions; the refresh tool of each provider is registered knowing which it is,
and that statement is held to the provider's own spec here.
"""

from __future__ import annotations

import pytest
from helpers.builtin_plugins import builtin_registry
from perdura.plugins.builtin.email.setup_tools import EmailSetupRefreshTool
from perdura.plugins.builtin.feishu.setup_tools import FeishuSetupRefreshTool
from perdura.plugins.builtin.im.setup_tools import IMSetupRefreshTool
from perdura.plugins.builtin.telegram.setup_tools import TelegramSetupRefreshTool
from perdura.plugins.builtin.weixin.setup_tools import WeixinSetupRefreshTool

_REFRESH_TOOLS: tuple[type[IMSetupRefreshTool], ...] = (
    EmailSetupRefreshTool,
    FeishuSetupRefreshTool,
    TelegramSetupRefreshTool,
    WeixinSetupRefreshTool,
)


@pytest.mark.parametrize("tool", _REFRESH_TOOLS, ids=lambda tool: tool.platform)
def test_refresh_states_a_challenge_exactly_where_the_provider_runs_one(
    tool: type[IMSetupRefreshTool],
) -> None:
    spec = builtin_registry().require_gateway_spec(tool.platform)

    assert tool.challenge_login is (spec.run_setup_session is not None)


def test_refresh_is_described_differently_with_and_without_a_challenge() -> None:
    described = {
        tool.challenge_login: tool.contract.description.replace(tool.platform, "")
        for tool in _REFRESH_TOOLS
    }

    assert set(described) == {True, False}
    assert described[True] != described[False]
