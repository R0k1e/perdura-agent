"""Feishu-owned provider onboarding tools."""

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

FEISHU_SETUP_MODULE = gateway_setup_module("feishu")


@builtin_tool(module=FEISHU_SETUP_MODULE)
class FeishuSetupBeginTool(IMSetupBeginTool):
    platform: ClassVar[str] = "feishu"
    contract = setup_begin_contract(
        platform, secret_fields=("app_secret", "encrypt_key", "verification_token")
    )


@builtin_tool(module=FEISHU_SETUP_MODULE)
class FeishuSetupRefreshTool(IMSetupRefreshTool):
    platform: ClassVar[str] = "feishu"
    challenge_login: ClassVar[bool] = True
    contract = setup_refresh_contract(platform, challenge_login=challenge_login)


FEISHU_SETUP_TOOLS = (
    FeishuSetupBeginTool,
    FeishuSetupRefreshTool,
)


__all__ = [
    "FEISHU_SETUP_MODULE",
    "FEISHU_SETUP_TOOLS",
    "FeishuSetupBeginTool",
    "FeishuSetupRefreshTool",
]
