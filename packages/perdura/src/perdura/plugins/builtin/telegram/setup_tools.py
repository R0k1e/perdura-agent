"""Telegram-owned provider onboarding tools."""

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

TELEGRAM_SETUP_MODULE = gateway_setup_module("telegram")


@builtin_tool(module=TELEGRAM_SETUP_MODULE)
class TelegramSetupBeginTool(IMSetupBeginTool):
    platform: ClassVar[str] = "telegram"
    contract = setup_begin_contract(platform, secret_fields=("token",))


@builtin_tool(module=TELEGRAM_SETUP_MODULE)
class TelegramSetupRefreshTool(IMSetupRefreshTool):
    platform: ClassVar[str] = "telegram"
    challenge_login: ClassVar[bool] = False
    contract = setup_refresh_contract(platform, challenge_login=challenge_login)


TELEGRAM_SETUP_TOOLS = (
    TelegramSetupBeginTool,
    TelegramSetupRefreshTool,
)


__all__ = [
    "TELEGRAM_SETUP_MODULE",
    "TELEGRAM_SETUP_TOOLS",
    "TelegramSetupBeginTool",
    "TelegramSetupRefreshTool",
]
