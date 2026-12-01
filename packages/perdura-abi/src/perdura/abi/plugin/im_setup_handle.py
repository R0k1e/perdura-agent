"""The Handle one provider onboarding session is awaited and stopped through.

A setup session has two waits with different clocks: obtaining the challenge
(a provider round trip) and the person completing it (bounded only by the
provider's own expiry and by a person). Each is one Handle operation, so each
completes once and wakes the owning Run once.
"""

from __future__ import annotations

from typing import ClassVar

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.plugin.im_setup_state import IMSetupState
from perdura.abi.tool.async_result import read_async_result
from perdura.abi.tool.definition import ToolReturnKind
from perdura.abi.tool.handle import (
    BaseHandle,
    CancellableMixin,
    HandleTool,
    ResultCapability,
)
from perdura.abi.tool.handle_ready import HandleIdentityKind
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
    ToolEffect,
    ToolGist,
    handle_method_contract,
)
from pydantic import Field

IM_SETUP_HANDLE_TYPE = "IMSetupHandle"


@builtin_handle
class IMSetupHandle(CancellableMixin, ResultCapability, BaseHandle):
    """Handle for one provider onboarding session's current round."""

    operation_id: OperationId = Field(frozen=True)
    session_id: str = Field(frozen=True)
    platform: str = Field(frozen=True)
    name: str = Field(frozen=True)
    contract: ClassVar[HandleSpec] = HandleSpec(
        native_identity_kind=HandleIdentityKind.IM_SETUP,
        handle_type=IM_SETUP_HANDLE_TYPE,
        tier=HandleDisclosureTier.CHAIN,
        description="Await, settle or cancel one provider onboarding session.",
        visible_prefix="comms.setup",
        resource_type="im_setup",
        identity_fields=("operation_id", "session_id", "platform", "name"),
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        protocols=(
            AsyncResultProtocol(
                method=handle_method_contract(
                    "get",
                    description=("Read the challenge or final state."),
                    signature="async def get() -> IMSetupStateDict",
                    executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({"operation.result.read"}),
                    effect=ToolEffect.OBSERVE,
                    result_authority=MessageAuthority.RUNTIME,
                ),
                result_authority=MessageAuthority.RUNTIME,
            ),
            CancellableProtocol(
                operation=IMOperation.SETUP_CANCEL.value,
                method=handle_method_contract(
                    "cancel",
                    description="Stop this onboarding session.",
                    signature="async def cancel() -> ControlStatusDict",
                    executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({IMOperation.SETUP_CANCEL.value}),
                    result_authority=MessageAuthority.RUNTIME,
                ),
            ),
        ),
        custom_methods=(
            handle_method_contract(
                "settle",
                description=(
                    "Return a Handle for the next browser challenge or final state."
                ),
                signature="async def settle() -> IMSetupHandle",
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.ASYNC_HANDLE,
                gist=ToolGist.VALUE,
                return_handle_type=IM_SETUP_HANDLE_TYPE,
                kernel_ops=frozenset({IMOperation.SETUP_SETTLE.value}),
                effect=ToolEffect.MUTATE,
                result_authority=MessageAuthority.RUNTIME,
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
        return IMSetupState.model_validate(
            validate_json_object_projection(committed, location="IMSetupHandle.get")
        ).model_dump(mode="json")

    class get(HandleTool):
        async def __call__(self) -> dict[str, object]:
            handle = _require_setup_handle(self._handle, method="get")
            return IMSetupHandle.result_value(
                await read_async_result(handle, operation_id=str(handle.operation_id))
            )

    class settle(HandleTool):
        async def __call__(self) -> IMSetupHandle:
            handle = _require_setup_handle(self._handle, method="settle")
            result = await get_sandbox_ctx().sys_call(
                IMOperation.SETUP_SETTLE.value,
                handle.identity_data(),
            )
            return build_setup_handle(
                validate_json_object_projection(
                    result,
                    location="IMSetupHandle.settle",
                )
            )

        @staticmethod
        def build_handle_method_data(
            handle: IMSetupHandle,
            parsed_args: JsonObject,
        ) -> JsonObject:
            del parsed_args
            return validate_json_object_projection(
                handle.identity_data(),
                location="IMSetupHandle.settle.identity",
            )

        @staticmethod
        def finalize_handle_method_result(
            handle: IMSetupHandle,
            result: object,
        ) -> IMSetupHandle:
            del handle
            return build_setup_handle(
                validate_json_object_projection(
                    result,
                    location="IMSetupHandle.settle",
                )
            )


def build_setup_handle(result: JsonObject) -> IMSetupHandle:
    """Build one round's Handle from what the kernel operation answered."""

    return IMSetupHandle(
        operation_id=OperationId(str(result.get("operation_id") or "")),
        session_id=str(result.get("session_id") or ""),
        platform=str(result.get("platform") or ""),
        name=str(result.get("name") or ""),
    )


def _require_setup_handle(handle: BaseHandle, *, method: str) -> IMSetupHandle:
    if not isinstance(handle, IMSetupHandle):
        raise TypeError(
            f"IMSetupHandle.{method} called on wrong handle type; "
            f"handle_type={type(handle).__qualname__!r}"
        )
    return handle


__all__ = ["IM_SETUP_HANDLE_TYPE", "IMSetupHandle", "build_setup_handle"]
