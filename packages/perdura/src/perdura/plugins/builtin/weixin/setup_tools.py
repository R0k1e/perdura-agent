"""Weixin-owned provider onboarding tools."""

from __future__ import annotations

from typing import ClassVar

from perdura.abi.plugin.gateway_setup_calls import gateway_setup_module
from perdura.abi.tool.registration import builtin_tool
from perdura.plugins.builtin.im.setup_tools import (
    IMSetupBeginTool,
    IMSetupRefreshTool,
    setup_begin_contract,
    setup_refresh_contract,
)

WEIXIN_SETUP_MODULE = gateway_setup_module("weixin")


@builtin_tool(module=WEIXIN_SETUP_MODULE)
class WeixinSetupBeginTool(IMSetupBeginTool):
    platform: ClassVar[str] = "weixin"
    contract = setup_begin_contract(platform, secret_fields=("token",))


@builtin_tool(module=WEIXIN_SETUP_MODULE)
class WeixinSetupRefreshTool(IMSetupRefreshTool):
    platform: ClassVar[str] = "weixin"
    challenge_login: ClassVar[bool] = True
    contract = setup_refresh_contract(platform, challenge_login=challenge_login)


WEIXIN_SETUP_TOOLS = (
    WeixinSetupBeginTool,
    WeixinSetupRefreshTool,
)


__all__ = [
    "WEIXIN_SETUP_MODULE",
    "WEIXIN_SETUP_TOOLS",
    "WeixinSetupBeginTool",
    "WeixinSetupRefreshTool",
]
