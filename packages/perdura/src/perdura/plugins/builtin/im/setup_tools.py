"""Reusable provider-onboarding tool surface for IM plugins.

An IM plugin owns the setup tools it exposes: it subclasses one base per
onboarding action, declares its ``platform``, and registers the two classes in
its own ``register()`` under ``comms.<platform>.setup``. Nothing here enumerates
platforms. Builtin plugin packages are registered in sorted path order, so ``im``
runs before ``telegram`` and ``weixin`` and cannot see their declarations, and a
plugin outside this package is never visible to it at all.

``begin`` and ``refresh`` each start a session and hand back the Handle that
owns it; each round's state arrives through that Handle's ``get()``.
"""

from __future__ import annotations

from typing import ClassVar

from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.gateway_setup_calls import (
    GatewaySetupMember,
    gateway_setup_tool,
)
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.plugin.im_setup_handle import (
    IM_SETUP_HANDLE_TYPE,
    IMSetupHandle,
    build_setup_handle,
)
from perdura.abi.plugin.ownership import RENDERED_OWNER_SCOPES
from perdura.abi.plugin.security import IM_CREDENTIAL_SINK
from perdura.abi.tool.definition import (
    ToolCallKind,
    ToolReturnKind,
    tool_contract,
)
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolGist,
    ToolSpec,
    ToolTier,
)
from perdura.plugins.builtin.im.im import IMToolBase
from perdura.primitive.secret_input import SecretInput


def setup_begin_contract(platform: str, *, secret_fields: tuple[str, ...]) -> ToolSpec:
    """The begin contract; ``secret_fields`` are the fields that accept a secret.

    A reference in one of them resolves on the Host under the ``im.credential``
    sink, and the sandbox redacts it from the call. A reference anywhere else
    is refused.
    """

    return tool_contract(
        name="begin",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({IMOperation.SETUP_BEGIN.value}),
        ),
        description=(
            "Start onboarding for an explicit profile name and return its setup "
            "handle at once; await setup_handle.get() on that Handle returns the state that needs the user (a QR "
            "or a link) or the final state."
        ),
        signature=(
            f"await {gateway_setup_tool(platform, GatewaySetupMember.BEGIN)}(name: str, *, scope: {RENDERED_OWNER_SCOPES}, force_new_login: bool = False, **fields: object) -> IMSetupHandle"
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.ASYNC_HANDLE,
        gist=ToolGist.VALUE,
        handle_type=IM_SETUP_HANDLE_TYPE,
        result_authority=MessageAuthority.RUNTIME,
        secret_inputs=tuple(
            SecretInput(
                path=f"fields.{name}",
                sink=IM_CREDENTIAL_SINK,
                plaintext_is_secret=True,
            )
            for name in secret_fields
        ),
    )


def setup_refresh_contract(platform: str, *, challenge_login: bool) -> ToolSpec:
    """The refresh contract, stating what refresh does for this provider.

    ``challenge_login`` is whether the provider logs in through a challenge
    the Host can issue again (a QR or a link). A provider without one has
    nothing to restart, and its sessions refuse refresh.
    """

    return tool_contract(
        name="refresh",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({IMOperation.SETUP_REFRESH.value}),
        ),
        description=(
            "Start a new challenge on an expired, failed or cancelled setup "
            "session that logs in through a challenge, and return its setup "
            "handle at once. A session begun with caller-supplied credentials "
            "has no challenge and is refused."
            if challenge_login
            else (
                f"{platform} logs in with caller-supplied credentials and has "
                "no challenge to restart, so every call is refused; begin a "
                f"new session with {gateway_setup_tool(platform, GatewaySetupMember.BEGIN)}."
            )
        ),
        signature=(
            f"await {gateway_setup_tool(platform, GatewaySetupMember.REFRESH)}(session_id: str) -> IMSetupHandle"
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.ASYNC_HANDLE,
        gist=ToolGist.VALUE,
        handle_type=IM_SETUP_HANDLE_TYPE,
        result_authority=MessageAuthority.RUNTIME,
    )


class _PlatformSetupStatefulTool(IMToolBase):
    """Onboarding tool addressed by an existing setup session id."""

    platform: ClassVar[str]

    def _session_id(self, session_id: str, *, action: GatewaySetupMember) -> str:
        normalized_session_id = session_id.strip()
        if not normalized_session_id:
            raise ValueError(
                f"{gateway_setup_tool(self.platform, action)}: session_id is required"
            )
        return normalized_session_id


class IMSetupBeginTool(IMToolBase):
    """Start or restart provider onboarding for one explicit profile name."""

    platform: ClassVar[str]

    async def __call__(
        self,
        name: str = "",
        *,
        scope: str,
        force_new_login: bool = False,
        **fields: object,
    ) -> IMSetupHandle:
        profile_name = name.strip()
        if not profile_name:
            raise ValueError(
                f"{gateway_setup_tool(self.platform, GatewaySetupMember.BEGIN)}: "
                "name is required"
            )
        return build_setup_handle(
            _setup_handle_result(
                await self._ctx.sys_call(
                    IMOperation.SETUP_BEGIN.value,
                    {
                        "platform": self.platform,
                        "name": profile_name,
                        "scope": scope,
                        "force_new_login": force_new_login,
                        "fields": fields,
                    },
                ),
                action=GatewaySetupMember.BEGIN,
                platform=self.platform,
            )
        )


class IMSetupRefreshTool(_PlatformSetupStatefulTool):
    """Replace an expired, failed, or cancelled artifact on the same session."""

    platform: ClassVar[str]
    # Whether this provider logs in through a challenge the Host can issue
    # again; it is the provider spec's ``run_setup_session`` being present.
    challenge_login: ClassVar[bool]

    async def __call__(self, session_id: str) -> IMSetupHandle:
        return build_setup_handle(
            _setup_handle_result(
                await self._ctx.sys_call(
                    IMOperation.SETUP_REFRESH.value,
                    {
                        "platform": self.platform,
                        "session_id": self._session_id(
                            session_id, action=GatewaySetupMember.REFRESH
                        ),
                    },
                ),
                action=GatewaySetupMember.REFRESH,
                platform=self.platform,
            )
        )


def _setup_handle_result(
    result: object,
    *,
    action: GatewaySetupMember,
    platform: str,
) -> JsonObject:
    if not isinstance(result, dict):
        raise RuntimeError(
            f"{gateway_setup_tool(platform, action)}: expected the new setup "
            f"handle's address; result_type={type(result).__name__}"
        )
    return validate_json_object_projection(
        result,
        location=f"{gateway_setup_tool(platform, action)}.result",
    )


__all__ = [
    "IMSetupBeginTool",
    "IMSetupRefreshTool",
    "setup_begin_contract",
    "setup_refresh_contract",
]
