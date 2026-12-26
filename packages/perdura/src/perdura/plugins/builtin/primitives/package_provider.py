"""The package commands of an Agent's code, each the work of its own call."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import (
    InvalidWheelFilename,
    canonicalize_name,
    parse_wheel_filename,
)
from perdura.abi.execution.agent_failure import OperationRefused, exception_text
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.handle_work import (
    HandleWork,
    HandleWorkCancellation,
    HandleWorkFailed,
    PreparedHandleWork,
    handle_token,
)
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.execution.run_owned_operations import require_run_owned_operations
from perdura.abi.execution.syscall import (
    OperationOutcome,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.host_ports import (
    KernelMethodBinding,
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.package_runtime import (
    PACKAGE_COMMAND_TIMEOUT_SECONDS,
    PackageAction,
    PackageCommandPort,
    PackageListRequest,
    PackageMutationRequest,
    PreparedPackageExecution,
)
from perdura.abi.plugin.permission import (
    PermissionLevel,
    PermissionRequirement,
    RuntimeResourcePermissionObject,
)
from perdura.abi.tool.gist import tail
from perdura.plugins.builtin.primitives.package import PACKAGE_CANCEL
from pydantic import BaseModel, ConfigDict


class PreparedPackageCancel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId


def _named_distribution(spec: str) -> str | None:
    """The canonical distribution a requirement or a wheel file names, if any."""

    if spec.endswith(".whl"):
        try:
            return canonicalize_name(parse_wheel_filename(Path(spec).name)[0])
        except InvalidWheelFilename:
            return None
    try:
        return canonicalize_name(Requirement(spec).name)
    except InvalidRequirement:
        return None


class PackageExecutionProvider:
    def __init__(
        self,
        run: PackageCommandPort,
        *,
        runtime_distributions: Callable[[], frozenset[str]],
    ) -> None:
        self._run = run
        self._runtime_distributions = runtime_distributions

    def _runtime_warning(self, action: PackageAction, spec: str | None) -> str | None:
        """Say so when an install names a distribution the sealed runtime holds.

        The sandbox loads the runtime's copy first, so the installed version is
        not the one this Context's Python uses.
        """

        if action is not PackageAction.INSTALL or spec is None:
            return None
        named = _named_distribution(spec)
        if named is None or named not in self._runtime_distributions():
            return None
        return (
            f"{named} is part of the Perdura runtime: this Context keeps importing the "
            "runtime's version, not the one installed into the Context environment."
        )

    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return (
            *(
                kernel_op(
                    f"runtime.package.{action.value}.start",
                    KernelMethodBinding(cls._unprepared, action, owner_type=cls),
                    module="me.packages",
                    # Bounds what precedes the Handle; the installer has its own time.
                    ceiling=SyscallCeiling.LOCAL,
                    prepare=KernelPreparationBinding(
                        KernelMethodBinding(cls._prepare, action, owner_type=cls),
                        owner_type=cls,
                    ),
                )
                for action in PackageAction
            ),
            kernel_op(
                PACKAGE_CANCEL,
                cls.cancel,
                module="me.packages",
                ceiling=SyscallCeiling.LOCAL,
                prepare=KernelPreparationBinding(cls._prepare_cancel, owner_type=cls),
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def shutdown(self) -> None:
        """The provider holds nothing: the runtime owns each running command."""

    async def _unprepared(
        self, action: PackageAction, arguments: dict[str, object], ctx: StepKernelCtx
    ) -> dict[str, object]:
        raise RuntimeError("Package commands execute only their prepared effect")

    async def _prepare(
        self, action: PackageAction, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        request = (
            PackageListRequest.model_validate(arguments)
            if action is PackageAction.LIST
            else PackageMutationRequest.model_validate(arguments)
        )
        prepared = await self._run.prepare(action, request, ctx)
        return PreparedHandleWork(
            provider_input=prepared.command,
            begin=partial(self._begin, prepared),
            # The command port counts it from when the installer may start.
            kept_timeout_seconds=PACKAGE_COMMAND_TIMEOUT_SECONDS,
            requirements=prepared.requirements,
            ownership=prepared.ownership,
            refusal_aliases=prepared.refusal_aliases,
            target_evidence=prepared.target_evidence,
            release=prepared.release,
        )

    async def _begin(
        self, prepared: PreparedPackageExecution, ctx: StepKernelCtx
    ) -> HandleWork:
        command = prepared.command
        if (command.context_id, command.run_id) != (ctx.context_id, ctx.run_id):
            raise PermissionError(
                "The prepared package command belongs to another execution"
            )
        prepared.transfer()
        request = command.request
        spec = request.spec if isinstance(request, PackageMutationRequest) else None
        action = command.action
        called = f"me.packages.{action.value}({'' if spec is None else repr(spec)})"
        package_id = handle_token(ctx.operation_id)

        def error(
            outcome: OperationOutcome,
            category: SyscallErrorCategory,
            summary: str,
            **details: JsonValue,
        ) -> SyscallError:
            return SyscallError(
                category=category,
                code=SyscallErrorCode(f"runtime_package_{outcome.value}"),
                developer=DeveloperDiagnostic(summary=summary),
                # The installer's own report, written for the Agent.
                agent_sentence=summary,
                details={
                    "package_id": package_id,
                    "action": action.value,
                    "spec": spec,
                    **details,
                },
            )

        # The command port starts the installer only after the call has started.
        may_have_acted = "It had started and may have taken effect."

        def stopped(outcome: OperationOutcome) -> SyscallError:
            if outcome is OperationOutcome.TIMED_OUT:
                return error(
                    outcome,
                    SyscallErrorCategory.TIMEOUT,
                    f"{called} reached its deadline. {may_have_acted}",
                )
            return error(
                outcome,
                SyscallErrorCategory.EXTERNAL,
                f"{called} was cancelled. {may_have_acted}",
            )

        async def run() -> JsonValue:
            try:
                result = await self._run(
                    prepared, ctx, operation_id=str(ctx.operation_id)
                )
            except TimeoutError:
                raise
            except Exception as failure:
                raise HandleWorkFailed(
                    error(
                        OperationOutcome.FAILED,
                        SyscallErrorCategory.EXTERNAL,
                        f"{called} failed: {exception_text(failure, named=True)}",
                    )
                ) from failure
            if result.exit_code == 0:
                return {
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                    "warning": self._runtime_warning(action, spec),
                }
            # The installer's own words say why it refused.
            stderr_tail = tail(result.stderr.strip())
            raise HandleWorkFailed(
                error(
                    OperationOutcome.FAILED,
                    SyscallErrorCategory.EXTERNAL,
                    f"{called} failed: the installer exited with status "
                    f"{result.exit_code}"
                    + (f": {stderr_tail}" if stderr_tail else "."),
                    exit_code=result.exit_code,
                    stderr_tail=stderr_tail,
                )
            )

        return HandleWork(handle={"package_id": package_id}, run=run, stopped=stopped)

    async def _prepare_cancel(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        operation_id = OperationId(str(arguments.get("operation_id") or ""))
        if not operation_id:
            raise OperationRefused(
                f"{PACKAGE_CANCEL}: it needs the package command to cancel."
            )
        record = require_run_owned_operations(ctx).handle_operation_record(operation_id)
        if (
            record is None
            or record.request.name
            not in {f"runtime.package.{action.value}.start" for action in PackageAction}
            or (record.context_id, record.run_id) != (ctx.context_id, ctx.run_id)
        ):
            raise PermissionError("Package operation belongs to another source")
        requirement = PermissionRequirement(
            object=RuntimeResourcePermissionObject(
                instance_id=ctx.instance_id,
                context_id=ctx.context_id,
                resource_kind="runtime_package",
                resource_identity=str(operation_id),
            ),
            level=PermissionLevel.READ_WRITE,
        )

        async def execute(
            command: PreparedPackageCancel, ctx: StepKernelCtx
        ) -> JsonValue:
            operations = require_run_owned_operations(ctx)
            if not isinstance(operations, HandleWorkCancellation):
                raise TypeError(
                    "Cancelling a package command requires its running work"
                )
            return {
                "ok": True,
                "cancelled": await operations.cancel_handle_work(command.operation_id),
            }

        return PreparedEffect(
            provider_input=PreparedPackageCancel(operation_id=operation_id),
            _execute=execute,
            requirements=(requirement,),
            ownership=(requirement,),
        )

    async def cancel(
        self, arguments: dict[str, object], ctx: StepKernelCtx
    ) -> dict[str, object]:
        raise RuntimeError("Package commands execute only their prepared effect")
