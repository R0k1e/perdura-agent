"""Sandbox-side IM connection and session management tools."""

from __future__ import annotations

from typing import ClassVar

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.gateway import (
    IMConfiguredProfileRow,
    IMDiscoveredSession,
    IMProfileStatus,
)
from perdura.abi.plugin.im_activation_handle import (
    IM_ACTIVATION_HANDLE_TYPE,
    IMActivationHandle,
    build_activation_handle,
)
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.tool.control_status import ControlState, control_status
from perdura.abi.tool.definition import (
    Tool,
    ToolCallKind,
    ToolReturnKind,
    tool_contract,
)
from perdura.abi.tool.handle import BaseHandle, HandleTool
from perdura.abi.tool.registration import builtin_handle, builtin_tool
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    HandleDisclosureTier,
    HandleFlagSummaryProjection,
    HandleMethodExecutorKind,
    HandleProjectionSelect,
    HandleProjectionSpec,
    HandleScalarProjection,
    HandleSpec,
    HandleStateSpec,
    ToolEffect,
    ToolGist,
    ToolTier,
    handle_method_contract,
    handle_python_contract,
)
from perdura.plugins.builtin.im.activation_policy import (
    im_verification_policy as im_verification_policy,
)
from perdura.plugins.builtin.im.docs import get_profile_workflow_description
from perdura.plugins.builtin.im.session_handle import IMSessionHandle
from perdura.primitive.identities import ContextId
from pydantic import Field, TypeAdapter, ValidationError

_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)
_CONFIGURED_PROFILE_ROWS_ADAPTER = TypeAdapter(list[IMConfiguredProfileRow])
_DISCOVERED_SESSION_ROWS_ADAPTER = TypeAdapter(list[IMDiscoveredSession])


def _require_im_configured_profile_handle(
    handle: BaseHandle,
) -> IMConfiguredProfileHandle:
    if not isinstance(handle, IMConfiguredProfileHandle):
        raise RuntimeError(
            "IM configured profile tool bound to non-IMConfiguredProfileHandle"
        )
    return handle


def _json_object(value: object, *, context: str) -> JsonObject:
    try:
        return _JSON_OBJECT_ADAPTER.validate_python(value)
    except Exception as exc:
        raise RuntimeError(
            f"{context}: expected JSON object data, got {type(value).__name__}"
        ) from exc


# The single tool_name that owns activation tool-result projection, shared by the
# agent-driven ``activate_for_context`` handle call and the runtime activation
# watcher fact. It is the ``activate_for_context`` handle method's visible name.
IM_ACTIVATE_TOOL_NAME = "comms.profile.activate_for_context"


# Display kinds routed to the shared IM handle-line projection. IM handle-state
# providers report the platform (or session) kind, all of which share one
# agent-visible projection profile.
_IM_DISPLAY_KINDS: tuple[str, ...] = (
    "im",
    "im_session",
    "feishu",
    "telegram",
    "i_message",
    "mattermost",
    "whats_app",
    "google_chat",
    "line",
    "signal",
    "zalo",
    "zalo_user",
    "matrix",
    "weixin",
    "yuanbao",
    "blue_bubbles",
    "sms",
    "teams",
)

# Semantic identity/detail fields shown on an IM handle line, in display order.
_IM_PROFILE_FIELD_KEYS: tuple[str, ...] = (
    "platform",
    "name",
    "runtime_status",
    "failure_stage",
    "last_error_type",
    "last_error",
    "guide",
)

_IM_HANDLE_STATE_SPEC = HandleStateSpec(
    projection=HandleProjectionSpec(
        kinds=_IM_DISPLAY_KINDS,
        fields=(
            *(
                HandleScalarProjection(
                    display_key=key,
                    select=HandleProjectionSelect.PRESENT,
                    clip=120,
                )
                for key in _IM_PROFILE_FIELD_KEYS
            ),
            HandleFlagSummaryProjection(
                display_key="caps",
                flags=(
                    ("inbound_supported", "in"),
                    ("outbound_supported", "out"),
                    ("attachment_supported", "files"),
                    ("reply_addressable", "reply"),
                ),
            ),
        ),
    ),
)


@builtin_handle
class IMConfiguredProfileHandle(BaseHandle):
    """Handle for one configured IM profile that can be connected by an agent."""

    platform: str = Field(frozen=True)
    name: str = Field(frozen=True)
    owner_context_id: ContextId = Field(frozen=True)
    scope: str = ""
    runtime_status: IMProfileStatus = IMProfileStatus.CONFIGURED
    generation_id: str = ""
    failure_stage: str = ""
    last_error_type: str = ""
    last_error: str = ""
    guide: str = ""
    ingress_mechanisms: tuple[str, ...] = ()
    inbound_supported: bool = False
    outbound_supported: bool = False
    attachment_supported: bool = False
    reply_addressable: bool = False
    requires_user_first_message: bool = False
    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="IMConfiguredProfileHandle",
        tier=HandleDisclosureTier.CHAIN,
        description=get_profile_workflow_description(),
        visible_prefix="comms.profile",
        resource_type="im",
        identity_fields=("platform", "name", "owner_context_id"),
        custom_methods=(
            handle_python_contract(
                "sessions",
                description="List discovered conversation sessions for this configured IM profile: this is a read-only discovery view and connects nothing.",
                signature="async def sessions() -> list[IMSessionHandle]",
                return_kind=ToolReturnKind.HANDLE_COLLECTION,
                gist=ToolGist.VALUE,
                return_handle_type="IMSessionHandle",
                kernel_ops=frozenset({IMOperation.LIST_SESSIONS.value}),
                effect=ToolEffect.OBSERVE,
                result_authority=MessageAuthority.RUNTIME,
            ),
            handle_method_contract(
                "activate_for_context",
                description=(
                    "Activate this profile with one short greeting in the current request language. "
                    "Omit chat_id to address only its verified setup person, when recorded. "
                    "Otherwise select an explicit discovered conversation. "
                    "Inspect profile.sessions(), choose its session_id as chat_id, and pass "
                    "that exact destination. Activation attaches it and queues its verification "
                    "greeting under the account and counterpart permissions. Supply one short "
                    "greeting in the current request language. Await the Handle for provider "
                    "acknowledgement; this is not a read receipt. If no conversation "
                    "is discovered and no verified setup person is recorded, ask for a first message. "
                    "A provider can explicitly require inbound before bot-first; other send errors "
                    "retain their actual failure or uncertain outcome. "
                    "A pending activation's send notice can name required_user_action. "
                    "For send_first_message, briefly ask the person in the current request "
                    "language to message the bot, then keep waiting on the same activation."
                ),
                signature="def activate_for_context(*, greeting: str, chat_id: str | None = None) -> IMActivationHandle",
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.ASYNC_HANDLE,
                gist=ToolGist.VALUE,
                return_handle_type=IM_ACTIVATION_HANDLE_TYPE,
                kernel_ops=frozenset({IMOperation.ACTIVATE_FOR_CONTEXT.value}),
                effect=ToolEffect.MUTATE,
                result_authority=MessageAuthority.RUNTIME,
            ),
            handle_method_contract(
                "disconnect",
                description=(
                    "Close the present connection of this configured IM profile. It stays "
                    "closed until its setup runs again, its saved settings change or the "
                    "Host restarts."
                ),
                signature="async def disconnect() -> ControlStatusDict",
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({IMOperation.DISCONNECT.value}),
                effect=ToolEffect.MUTATE,
                result_authority=MessageAuthority.RUNTIME,
            ),
        ),
        state=_IM_HANDLE_STATE_SPEC,
    )

    class sessions(HandleTool):
        async def __call__(self) -> list[IMSessionHandle]:
            handle = _require_im_configured_profile_handle(self._handle)
            ctx = get_sandbox_ctx()
            return await _list_sessions_for_profile(
                ctx,
                profile_handle=handle,
            )

    class activate_for_context(HandleTool):
        async def __call__(
            self, *, greeting: str, chat_id: str | None = None
        ) -> IMActivationHandle:
            raise RuntimeError(
                "IMConfiguredProfileHandle.activate_for_context requires kernel dispatch"
            )

        @classmethod
        def build_handle_method_data(
            cls,
            handle: BaseHandle,
            parsed_args: JsonObject,
        ) -> JsonObject:
            profile_handle = _require_im_configured_profile_handle(handle)
            return {
                "platform": profile_handle.platform,
                "name": profile_handle.name,
                "chat_id": parsed_args.get("chat_id"),
                "greeting": parsed_args.get("greeting"),
            }

        @classmethod
        def finalize_handle_method_result(
            cls, handle: BaseHandle, result: object
        ) -> IMActivationHandle:
            del handle
            return build_activation_handle(
                _json_object(
                    result,
                    context="IMConfiguredProfileHandle.activate_for_context",
                )
            )

    class disconnect(HandleTool):
        async def __call__(self) -> JsonObject:
            raise RuntimeError(
                "IMConfiguredProfileHandle.disconnect requires kernel dispatch"
            )

        @classmethod
        async def build_handle_method_data(
            cls,
            handle: BaseHandle,
            _parsed_args: JsonObject,
        ) -> JsonObject:
            profile_handle = _require_im_configured_profile_handle(handle)
            return _json_object(
                {
                    "platform": profile_handle.platform,
                    "name": profile_handle.name,
                },
                context="IMConfiguredProfileHandle.disconnect.build_handle_method_data",
            )

        @classmethod
        def validate_handle_method_result(cls, result: object) -> dict[str, object]:
            if not isinstance(result, dict):
                raise RuntimeError(
                    "IMConfiguredProfileHandle.disconnect: expected dict result from im.disconnect"
                )
            return {str(key): value for key, value in result.items()}

        @classmethod
        def finalize_handle_method_result(
            cls, handle: BaseHandle, result: object
        ) -> JsonObject:
            del handle
            _json_object(
                result,
                context="IMConfiguredProfileHandle.disconnect.finalize_handle_method_result",
            )
            return control_status(ControlState.DISCONNECTED)


class IMToolBase(Tool):
    """Shared sandbox-context capture for every IM-family tool."""

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx


def _build_im_session_handle(
    *,
    platform: str,
    name: str,
    discovered: IMDiscoveredSession,
    owner_context_id: ContextId,
) -> IMSessionHandle:
    if discovered.platform != platform or discovered.name != name:
        raise ValueError(
            "_build_im_session_handle: discovery identity does not match profile; "
            f"actual_platform={discovered.platform!r} actual_name={discovered.name!r} "
            f"expected_platform={platform!r} expected_name={name!r}"
        )
    return IMSessionHandle(
        channel_id=discovered.channel_id or "",
        platform=discovered.platform,
        name=discovered.name,
        owner_context_id=owner_context_id,
        session_id=discovered.session_id,
        status=discovered.status,
        title=discovered.title,
        display_name=discovered.display_name,
    )


async def _list_sessions_for_profile(
    ctx: ISandboxCtx,
    *,
    profile_handle: IMConfiguredProfileHandle,
) -> list[IMSessionHandle]:
    result = await ctx.sys_call(
        IMOperation.LIST_SESSIONS.value,
        {
            "platform": profile_handle.platform,
            "name": profile_handle.name,
        },
    )
    try:
        rows = _DISCOVERED_SESSION_ROWS_ADAPTER.validate_python(result)
    except ValidationError as exc:
        raise ValueError(
            "comms.profile.sessions: the backend reply is not a list of "
            f"discovered-session rows; result_type={type(result).__qualname__!r} "
            f"errors={exc.errors(include_url=False, include_input=False)!r}"
        ) from exc
    return [
        _build_im_session_handle(
            platform=profile_handle.platform,
            name=profile_handle.name,
            discovered=row,
            owner_context_id=ctx.context_id,
        )
        for row in rows
    ]


@builtin_tool(module="comms")
class ListConfiguredTool(IMToolBase):
    contract = tool_contract(
        name="list_configured",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({IMOperation.LIST_CONFIGURED.value}),
        ),
        description="List configured IM profiles. Configuration and runtime status are backend-authoritative; profile.sessions() lists discovered sessions and does not connect automatically.",
        signature="await comms.list_configured() -> list[IMConfiguredProfileHandle]",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.HANDLE_COLLECTION,
        gist=ToolGist.VALUE,
        handle_type="IMConfiguredProfileHandle",
        effect=ToolEffect.OBSERVE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> list[IMConfiguredProfileHandle]:
        result = await self._ctx.sys_call(IMOperation.LIST_CONFIGURED.value, {})
        try:
            rows = _CONFIGURED_PROFILE_ROWS_ADAPTER.validate_python(result)
        except ValidationError as exc:
            raise ValueError(
                "comms.list_configured: the backend reply is not a list of "
                f"configured-profile rows; result_type={type(result).__qualname__!r} "
                f"errors={exc.errors(include_url=False, include_input=False)!r}"
            ) from exc
        return [
            _configured_profile_handle(row, owner_context_id=self._ctx.context_id)
            for row in rows
        ]


def _configured_profile_handle(
    row: IMConfiguredProfileRow,
    *,
    owner_context_id: ContextId,
) -> IMConfiguredProfileHandle:
    return IMConfiguredProfileHandle(
        owner_context_id=owner_context_id,
        platform=row.platform,
        name=row.name,
        scope=row.scope.value,
        runtime_status=row.status,
        generation_id=row.generation_id,
        failure_stage=row.failure_stage,
        last_error_type=row.last_error_type,
        last_error=row.last_error,
        guide=row.guide,
        ingress_mechanisms=tuple(item.value for item in row.ingress_mechanisms),
        inbound_supported=row.inbound_supported,
        outbound_supported=row.outbound_supported,
        attachment_supported=row.attachment_supported,
        reply_addressable=row.reply_addressable,
        requires_user_first_message=row.requires_user_first_message,
    )
