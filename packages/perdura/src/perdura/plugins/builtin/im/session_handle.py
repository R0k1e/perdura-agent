"""Concrete IM/dashboard plugin session handle with one stable backing channel."""

from __future__ import annotations

from typing import ClassVar

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.gateway import IM_SESSION_HANDLE_TYPE
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.abi.tool.communication_message import (
    CommunicationMessageHandle,
    send_to_channel,
)
from perdura.abi.tool.handle import BaseHandle, HandleTool
from perdura.abi.tool.registration import builtin_handle
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleProjectionSpec,
    HandleScalarProjection,
    HandleSpec,
    HandleStateSpec,
    InteractionEndpointProtocol,
    ToolGist,
    ToolReturnKind,
    handle_python_contract,
)
from perdura.abi.tool.visible_handles import (
    ChannelHandle,
    _ChannelSendProjectionOwnerBase,
    channel_endpoint_protocol,
)
from perdura.plugins.builtin.im.session_after_state import im_session_attachment
from perdura.plugins.builtin.im.session_policy import (
    json_object,
)
from perdura.primitive.identities import ContextId
from pydantic import Field

_ATTACHED_IM_SESSION_STATUSES = frozenset({"attached", "ready"})


@builtin_handle
class IMSessionHandle(ChannelHandle):
    """Handle for one concrete IM or dashboard session: a person reads it."""

    platform: str = Field(frozen=True)
    name: str = Field(frozen=True)
    channel_id: str = ""
    session_id: str = Field(frozen=True)
    status: str = "discovered"
    host_managed: bool = False
    title: str = ""
    display_name: str = ""
    person_present: bool = Field(default=True, frozen=True)
    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type=IM_SESSION_HANDLE_TYPE,
        tier=HandleDisclosureTier.RESIDENT,
        description=(
            "Attach and communicate through one concrete external IM session."
        ),
        visible_prefix="comms.session",
        resource_type="im",
        identity_fields=("platform", "name", "session_id", "owner_context_id"),
        protocols=(
            channel_endpoint_protocol("im_session", required_identity_fields=()),
            InteractionEndpointProtocol(
                receiver="im_session",
                required_identity_fields=(),
            ),
        ),
        custom_methods=(
            handle_python_contract(
                "attach",
                description=(
                    "Bind this session's incoming messages to this Agent without a verification greeting. activate_for_context attaches and sends the greeting; attach only changes delivery binding."
                ),
                signature="async def attach() -> IMSessionAttachmentDict",
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({ChannelOperation.ATTACH_IM_SESSION.value}),
                result_authority=MessageAuthority.RUNTIME,
            ),
            handle_python_contract(
                "detach",
                description="Detach this IM session endpoint from its current primary channel.",
                signature="async def detach() -> IMSessionAttachmentDict",
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({ChannelOperation.DETACH_IM_SESSION.value}),
                result_authority=MessageAuthority.RUNTIME,
            ),
        ),
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(display_key="status", clip=32),
                    HandleScalarProjection(display_key="display_name", clip=80),
                )
            ),
        ),
        # send/messages/thread and the interaction methods are
        # byte-identical to ChannelHandle's;
        # attach/detach are genuinely new here and still render in full.
        # catalog.py's fold verifies the match method by method rather than
        # trusting this declaration.
        contract_shared_with="ChannelHandle",
    )

    async def _addressed_channel_id(self, *, method_name: str) -> str:
        if self.host_managed:
            if self.channel_id.strip() == "":
                raise RuntimeError(
                    f"IMSessionHandle.{method_name}: this session is unavailable; reconnect the configured profile."
                )
            if self.status.strip() == "":
                self.status = "ready"
            return self.channel_id
        if (
            self.status.strip() not in _ATTACHED_IM_SESSION_STATUSES
            or self.channel_id.strip() == ""
        ):
            raise RuntimeError(
                f"IMSessionHandle.{method_name}: attach this session before sending; activate_for_context also sends a verification greeting."
            )
        return self.channel_id

    class send(_ChannelSendProjectionOwnerBase, HandleTool):
        async def __call__(
            self,
            text: str | OpaqueSecretRef,
            *,
            reply_to: object = None,
            files: list[str] | None = None,
        ) -> CommunicationMessageHandle:
            handle = _require_im_session_handle(self._handle)
            channel_id = await handle._addressed_channel_id(method_name="send")
            return await send_to_channel(
                channel_id,
                text,
                reply_to=reply_to,
                files=files,
            )

    class attach(HandleTool):
        async def __call__(self) -> JsonObject:
            handle = _require_im_session_handle(self._handle)
            if handle.host_managed:
                raise RuntimeError(
                    "IMSessionHandle.attach: host-managed sessions are already attached"
                )
            ctx = get_sandbox_ctx()
            result = await ctx.sys_call(
                ChannelOperation.ATTACH_IM_SESSION.value,
                {
                    "platform": handle.platform,
                    "name": handle.name,
                    "chat_id": handle.session_id,
                    "title": handle.title,
                    "display_name": handle.display_name,
                },
            )
            result_map = json_object(result, context="IMSessionHandle.attach")
            resolved_channel_id = str(result_map.get("channel_id") or "").strip()
            if resolved_channel_id == "":
                raise RuntimeError(
                    "IMSessionHandle.attach: missing channel_id in result"
                )
            handle.channel_id = resolved_channel_id
            attached_owner = result_map.get("owner_context_id")
            if attached_owner != handle.owner_context_id:
                raise RuntimeError("IM session attachment belongs to another Context")
            handle.status = str(result_map.get("status") or "ready")
            return im_session_attachment(attached=True, status=handle.status)

    class detach(HandleTool):
        async def __call__(self) -> JsonObject:
            handle = _require_im_session_handle(self._handle)
            if handle.host_managed:
                raise RuntimeError(
                    "IMSessionHandle.detach: host-managed sessions cannot be detached"
                )
            ctx = get_sandbox_ctx()
            result = await ctx.sys_call(
                ChannelOperation.DETACH_IM_SESSION.value,
                {
                    "platform": handle.platform,
                    "name": handle.name,
                    "chat_id": handle.session_id,
                },
            )
            result_map = json_object(result, context="IMSessionHandle.detach")
            handle.channel_id = str(result_map.get("channel_id") or "").strip()
            attached_owner = result_map.get("owner_context_id")
            if attached_owner is not None:
                raise RuntimeError(
                    "Detached IM session still states an attachment owner"
                )
            handle.status = str(result_map.get("status") or "discovered")
            return im_session_attachment(attached=False, status=handle.status)


def build_dashboard_session_handle(
    *,
    session_id: str,
    channel_id: str,
    owner_context_id: ContextId,
    status: str = "ready",
    title: str = "Dashboard",
    display_name: str = "Dashboard",
) -> IMSessionHandle:
    """Build the kernel-internal session backing `me.dashboard`."""
    return IMSessionHandle(
        platform="dashboard",
        name="default",
        session_id=session_id,
        channel_id=channel_id,
        owner_context_id=owner_context_id,
        status=status,
        host_managed=True,
        title=title,
        display_name=display_name,
    )


def _require_im_session_handle(handle: BaseHandle) -> IMSessionHandle:
    if not isinstance(handle, IMSessionHandle):
        raise RuntimeError("IM session handle tool bound to non-IMSessionHandle")
    return handle


__all__ = ["IMSessionHandle", "build_dashboard_session_handle"]
