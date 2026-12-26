"""me.packages and the asynchronous Handle each of its commands returns."""

from __future__ import annotations

from typing import ClassVar

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.async_result import AsyncResultMixin
from perdura.abi.tool.definition import ToolReturnKind
from perdura.abi.tool.handle import BaseHandle, CancellableMixin, HandleTool
from perdura.abi.tool.handle_status import HandleIdentityKind
from perdura.abi.tool.registration import builtin_handle
from perdura.abi.tool.specification import (
    AsyncResultProtocol,
    CancellableProtocol,
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleMethodSpec,
    HandleSpec,
    ToolEffect,
    ToolGist,
    handle_method_contract,
)
from perdura.primitive.identities import ContextId
from pydantic import Field, TypeAdapter

PACKAGE_CANCEL = "runtime.package.cancel"


@builtin_handle
class PackageHandle(CancellableMixin, AsyncResultMixin, BaseHandle):
    """One package command in this Run's environment."""

    operation_id: OperationId = Field(frozen=True)
    package_id: str = Field(frozen=True)
    contract: ClassVar[HandleSpec] = HandleSpec(
        native_identity_kind=HandleIdentityKind.RUNTIME_PACKAGE,
        handle_type="PackageHandle",
        tier=HandleDisclosureTier.CHAIN,
        description=(
            "Await or cancel a package install, removal or listing: it returns "
            "stdout, stderr and warning, and raises OperationFailed when the "
            "installer exited non-zero or could not fetch."
        ),
        visible_prefix="package",
        resource_type="runtime_package",
        identity_fields=("operation_id", "package_id"),
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        protocols=(
            AsyncResultProtocol(
                gist=ToolGist.VALUE,
                result_authority=MessageAuthority.RUNTIME,
            ),
            CancellableProtocol(
                operation=PACKAGE_CANCEL,
                method=handle_method_contract(
                    "cancel",
                    description="Stop this package command before it finishes.",
                    signature="async def cancel() -> ControlStatusDict",
                    executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({PACKAGE_CANCEL}),
                    result_authority=MessageAuthority.RUNTIME,
                ),
            ),
        ),
    )

    @classmethod
    def result_value(cls, committed: object) -> dict[str, object]:
        if not isinstance(committed, dict):
            raise ValueError("PackageHandle.get: expected package command output")
        return TypeAdapter(dict[str, object]).validate_python(committed)


async def _start_package_command(operation: str, spec: str | None) -> PackageHandle:
    """Start one package command through its unchanged kernel operation."""

    result = await get_sandbox_ctx().sys_call(
        f"runtime.package.{operation}.start",
        {} if spec is None else {"spec": spec},
    )
    if not isinstance(result, dict):
        raise ValueError("me.packages: expected operation metadata")
    return PackageHandle(
        operation_id=OperationId(str(result["operation_id"])),
        package_id=str(result["package_id"]),
    )


def _package_command(
    name: str, *, description: str, signature: str, effect: ToolEffect
) -> HandleMethodSpec:
    return handle_method_contract(
        name,
        description=description,
        signature=signature,
        executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
        return_kind=ToolReturnKind.ASYNC_HANDLE,
        gist=ToolGist.VALUE,
        return_handle_type="PackageHandle",
        kernel_ops=frozenset({f"runtime.package.{name}.start"}),
        effect=effect,
        result_authority=MessageAuthority.RUNTIME,
    )


@builtin_handle
class PackagesHandle(BaseHandle):
    """``me.packages``: the Python distributions of this Context's environment."""

    context_id: ContextId = Field(frozen=True)
    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="PackagesHandle",
        tier=HandleDisclosureTier.RESIDENT,
        description="me.packages: the Python distributions in this Context's environment.",
        visible_prefix="packages",
        resource_type="python_environment",
        identity_fields=("context_id",),
        custom_methods=(
            _package_command(
                "install",
                description="Install a distribution spec, never an interpreter path, into this Context's Python environment. Await the returned Handle before importing; it raises OperationFailed on installation failure.",
                signature="def install(spec: str) -> PackageHandle",
                effect=ToolEffect.MUTATE,
            ),
            _package_command(
                "list",
                description="List installed Python distributions in this Context's environment. The ready Handle returns the command output with a JSON list in stdout.",
                signature="def list() -> PackageHandle",
                effect=ToolEffect.MUTATE,
            ),
            _package_command(
                "remove",
                description="Remove a Python distribution from this Context's environment. Already imported modules remain in the live interpreter.",
                signature="def remove(spec: str) -> PackageHandle",
                effect=ToolEffect.MUTATE,
            ),
        ),
    )

    class install(HandleTool):
        async def __call__(self, spec: str) -> PackageHandle:
            return await _start_package_command("install", spec)

    class list(HandleTool):
        async def __call__(self) -> PackageHandle:
            return await _start_package_command("list", None)

    class remove(HandleTool):
        async def __call__(self, spec: str) -> PackageHandle:
            return await _start_package_command("remove", spec)


__all__ = ["PACKAGE_CANCEL", "PackageHandle", "PackagesHandle"]
