"""Email-owned provider onboarding tools."""

from __future__ import annotations

from typing import ClassVar

from perdura.abi.plugin.email_credentials import (
    MICROSOFT_REFRESH_FIELD,
    MICROSOFT_SIGN_IN_FIELD,
)
from perdura.abi.plugin.gateway_setup_calls import gateway_setup_module
from perdura.abi.plugin.im_setup_handle import IMSetupHandle
from perdura.abi.tool.registration import builtin_tool
from perdura.plugins.builtin.email.setup_defaults import email_setup_fields
from perdura.plugins.builtin.im.setup_tools import (
    IMSetupBeginTool,
    IMSetupRefreshTool,
    setup_begin_contract,
    setup_refresh_contract,
)

EMAIL_SETUP_MODULE = gateway_setup_module("email")


@builtin_tool(module=EMAIL_SETUP_MODULE)
class EmailSetupBeginTool(IMSetupBeginTool):
    platform: ClassVar[str] = "email"
    contract = setup_begin_contract(
        platform,
        secret_fields=(
            "username",
            "password",
            MICROSOFT_SIGN_IN_FIELD,
            MICROSOFT_REFRESH_FIELD,
        ),
    )

    async def __call__(
        self,
        name: str = "",
        *,
        scope: str = "context",
        force_new_login: bool = False,
        **fields: object,
    ) -> IMSetupHandle:
        return await super().__call__(
            name,
            scope=scope,
            force_new_login=force_new_login,
            **email_setup_fields(fields),
        )


@builtin_tool(module=EMAIL_SETUP_MODULE)
class EmailSetupRefreshTool(IMSetupRefreshTool):
    platform: ClassVar[str] = "email"
    challenge_login: ClassVar[bool] = True
    contract = setup_refresh_contract(platform, challenge_login=challenge_login)


EMAIL_SETUP_TOOLS = (
    EmailSetupBeginTool,
    EmailSetupRefreshTool,
)


__all__ = [
    "EMAIL_SETUP_MODULE",
    "EMAIL_SETUP_TOOLS",
    "EmailSetupBeginTool",
    "EmailSetupRefreshTool",
]
