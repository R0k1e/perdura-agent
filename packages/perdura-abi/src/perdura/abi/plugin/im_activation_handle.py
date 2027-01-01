"""The Handle one configured IM profile's activation is awaited through.

An activation stays pending while its canonical greeting delivery is pending.
Provider acknowledgement completes it; cancellation and definitive failure are
terminal outcomes too. A timeout around the Agent's await bounds that wait, not
the send.
"""

from __future__ import annotations

from typing import ClassVar

from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.gateway import IMActivationResult
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.tool.async_result import AsyncResultMixin
from perdura.abi.tool.definition import ToolReturnKind
from perdura.abi.tool.handle import (
    BaseHandle,
    CancellableMixin,
)
from perdura.abi.tool.handle_status import HandleIdentityKind
from perdura.abi.tool.registration import builtin_handle
from perdura.abi.tool.specification import (
    AsyncResultProtocol,
    CancellableProtocol,
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleProjectionSource,
    HandleProjectionSpec,
    HandleScalarProjection,
    HandleSpec,
    HandleStateSpec,
    ToolGist,
    handle_method_contract,
)
from pydantic import Field

IM_ACTIVATION_HANDLE_TYPE = "IMActivationHandle"


@builtin_handle
class IMActivationHandle(CancellableMixin, AsyncResultMixin, BaseHandle):
    """Handle for one profile's activation in the calling Context."""

    operation_id: OperationId = Field(frozen=True)
    activation_id: str = Field(frozen=True)
    platform: str = Field(frozen=True)
    name: str = Field(frozen=True)
    contract: ClassVar[HandleSpec] = HandleSpec(
        native_identity_kind=HandleIdentityKind.IM_ACTIVATION,
        handle_type=IM_ACTIVATION_HANDLE_TYPE,
        tier=HandleDisclosureTier.CHAIN,
        description=(
            "Await or cancel one IM profile activation until its confirmation send "
            "has a terminal provider outcome. Provider acceptance is not a read receipt. "
            "Awaiting it returns status 'connected' when the provider acknowledged "
            "the greeting, or 'attached_by_first_message' when the person's first "
            "message attached the session and is in your conversation; a "
            "definitive send failure raises OperationFailed."
        ),
        visible_prefix="comms.activation",
        resource_type="im_activation",
        identity_fields=("operation_id", "activation_id", "platform", "name"),
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        protocols=(
            AsyncResultProtocol(
                gist=ToolGist.VALUE,
                result_authority=MessageAuthority.RUNTIME,
            ),
            CancellableProtocol(
                operation=IMOperation.ACTIVATION_CANCEL.value,
                method=handle_method_contract(
                    "cancel",
                    description=(
                        "Stop waiting: a later first message on this profile "
                        "is no longer attached to this Context."
                    ),
                    signature="async def cancel() -> ControlStatusDict",
                    executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({IMOperation.ACTIVATION_CANCEL.value}),
                    result_authority=MessageAuthority.RUNTIME,
                ),
            ),
        ),
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(
                        display_key="platform",
                        source=HandleProjectionSource.IDENTITY_THEN_DETAILS,
                    ),
                    HandleScalarProjection(
                        display_key="name",
                        source=HandleProjectionSource.IDENTITY_THEN_DETAILS,
                    ),
                )
            ),
        ),
    )

    @classmethod
    def result_value(cls, committed: object) -> dict[str, object]:
        return IMActivationResult.model_validate(
            validate_json_object_projection(
                committed, location="IMActivationHandle.get"
            )
        ).model_dump(mode="json")

    async def get(self) -> object:
        """Await this Handle, as a package of v0.1.4 does."""

        return await self


def build_activation_handle(result: JsonObject) -> IMActivationHandle:
    """Build the Handle from what the activation kernel operation answered."""

    return IMActivationHandle(
        operation_id=OperationId(str(result.get("operation_id") or "")),
        activation_id=str(result.get("activation_id") or ""),
        platform=str(result.get("platform") or ""),
        name=str(result.get("name") or ""),
    )


__all__ = [
    "IM_ACTIVATION_HANDLE_TYPE",
    "IMActivationHandle",
    "build_activation_handle",
]
