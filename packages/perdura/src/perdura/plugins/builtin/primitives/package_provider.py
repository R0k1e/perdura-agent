"""One package operation authority, using the host's managed process port."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Callable
from functools import partial
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import (
    InvalidWheelFilename,
    canonicalize_name,
    parse_wheel_filename,
)
from perdura.abi.execution.agent_failure import exception_text
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_owned_operations import (
    RunOwnedOperationPort,
    require_run_owned_operations,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.json import JsonObject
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
    PreparedPackageCommand,
    PreparedPackageExecution,
)
from perdura.abi.tool.gist import tail
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithError,
    HandleCompletionWithResult,
    HandleOperationSubmission,
    RuntimePackageIdentity,
)
from perdura.abi.tool.results import ShellResult
from perdura.plugins.tool.handle_completion_tasks import (
    CompletionSettlement,
    HandleCompletionTasks,
    HandleOperationCancelled,
    await_operation_outcome,
)
from perdura.primitive.identities import ContextId, OperationId, RunId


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
        self._completions = HandleCompletionTasks()

    def _runtime_warning(self, identity: RuntimePackageIdentity) -> str | None:
        """Say so when an install names a distribution the sealed runtime holds.

        The sandbox loads the runtime's copy first, so the installed version is
        not the one this Context's Python uses.
        """

        if identity.action != PackageAction.INSTALL.value or identity.spec is None:
            return None
        named = _named_distribution(identity.spec)
        if named is None:
            return None
        if named not in self._runtime_distributions():
            return None
        return (
            f"{named} is part of the Perdura runtime: this Context keeps importing the "
            "runtime's version, not the one installed into the Context environment."
        )

    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            kernel_op(
                f"runtime.package.{action.value}.start",
                KernelMethodBinding(cls._unprepared, action, owner_type=cls),
                module="me.packages",
                # Returns a Handle; the installer runs in its own task.
                ceiling=SyscallCeiling.LOCAL,
                prepare=KernelPreparationBinding(
                    KernelMethodBinding(cls._prepare, action, owner_type=cls),
                    owner_type=cls,
                ),
            )
            for action in PackageAction
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def open_context(self, context_id: ContextId) -> None:
        await self._completions.open_context(context_id)

    async def release_context(self, context_id: ContextId) -> None:
        await self._completions.release_context(context_id)

    async def shutdown(self) -> None:
        await self._completions.shutdown()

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
        return PreparedEffect(
            provider_input=prepared.command,
            _execute=partial(self._start, prepared=prepared),
            requirements=prepared.requirements,
            ownership=prepared.ownership,
            refusal_aliases=prepared.refusal_aliases,
            target_evidence=prepared.target_evidence,
            _close=prepared.close,
        )

    async def _start(
        self,
        command: PreparedPackageCommand,
        ctx: StepKernelCtx,
        *,
        prepared: PreparedPackageExecution,
    ) -> JsonObject:
        if command != prepared.command:
            raise PermissionError("Package execution must use its frozen command")
        if (command.context_id, command.run_id) != (ctx.context_id, ctx.run_id):
            raise PermissionError(
                "The prepared package command belongs to another execution"
            )
        spec = (
            command.request.spec
            if isinstance(command.request, PackageMutationRequest)
            else None
        )
        action = command.action
        package_id = secrets.token_hex(6)
        operation_id = OperationId(
            f"handle:runtime-package:{ctx.context_id}:{package_id}"
        )
        identity = RuntimePackageIdentity(
            package_id=package_id, action=action.value, spec=spec
        )
        operation = f"runtime.package.{action.value}"
        operations = require_run_owned_operations(ctx)
        await operations.submit_handle_operation(
            HandleOperationSubmission(
                operation_id=operation_id,
                identity=identity,
                operation=operation,
                timeout_seconds=PACKAGE_COMMAND_TIMEOUT_SECONDS,
            )
        )
        prepared.transfer()
        try:
            task = asyncio.create_task(
                self._run(prepared, ctx, operation_id=str(operation_id)),
                name=f"runtime-package-{package_id}",
            )
        except BaseException:
            prepared.release()
            raise
        task.add_done_callback(lambda _finished: prepared.release())
        context_id = ctx.context_id
        run_id = ctx.run_id

        async def close() -> None:
            task.cancel()
            await asyncio.wait({task})

        self._completions.register_context_work(
            operation_id, context_id=context_id, run_id=run_id, close=close
        )
        task.add_done_callback(
            lambda finished: self._finished(
                finished,
                operations=operations,
                operation_id=operation_id,
                identity=identity,
                operation=operation,
                context_id=context_id,
                run_id=run_id,
            )
        )
        return {"operation_id": str(operation_id), "package_id": package_id}

    def _finished(
        self,
        task: asyncio.Task[ShellResult],
        *,
        operations: RunOwnedOperationPort,
        operation_id: OperationId,
        identity: RuntimePackageIdentity,
        operation: str,
        context_id: ContextId,
        run_id: RunId | None,
    ) -> None:
        if not task.cancelled():
            task.exception()
        self._completions.schedule(
            operation_id,
            lambda: self._complete(
                task,
                operations=operations,
                operation_id=operation_id,
                identity=identity,
                operation=operation,
            ),
            context_id=context_id,
            run_id=run_id,
            settlement=CompletionSettlement(
                operations=operations, identity=identity, operation=operation
            ),
        )

    async def _complete(
        self,
        task: asyncio.Task[ShellResult],
        *,
        operations: RunOwnedOperationPort,
        operation_id: OperationId,
        identity: RuntimePackageIdentity,
        operation: str,
    ) -> None:
        command = _command_name(identity)
        details: JsonObject = {
            "package_id": identity.package_id,
            "action": identity.action,
            "spec": identity.spec,
        }
        try:
            result = await await_operation_outcome(task)
        except HandleOperationCancelled:
            status = OperationOutcome.CANCELLED
            category = SyscallErrorCategory.EXTERNAL
            summary = f"{command} was cancelled."
        except TimeoutError:
            status = OperationOutcome.TIMED_OUT
            category = SyscallErrorCategory.TIMEOUT
            summary = f"{command} reached its deadline."
        except Exception as failure:
            status = OperationOutcome.FAILED
            category = SyscallErrorCategory.EXTERNAL
            summary = f"{command} failed: {exception_text(failure, named=True)}"
        else:
            if result.exit_code == 0:
                await operations.complete_handle_operation(
                    HandleCompletionWithResult(
                        operation_id=operation_id,
                        identity=identity,
                        operation=operation,
                        result=SyscallResult(
                            value={
                                "stdout": result.stdout,
                                "stderr": result.stderr,
                                "warning": self._runtime_warning(identity),
                            }
                        ),
                    )
                )
                return
            # The installer ran and refused: nothing was installed, so the
            # Operation failed, and the installer's own words say why.
            status = OperationOutcome.FAILED
            category = SyscallErrorCategory.EXTERNAL
            stderr_tail = tail(result.stderr.strip())
            summary = (
                f"{command} failed: the installer exited with status {result.exit_code}"
                + (f": {stderr_tail}" if stderr_tail else ".")
            )
            details = {
                **details,
                "exit_code": result.exit_code,
                "stderr_tail": stderr_tail,
            }
        await operations.complete_handle_operation(
            HandleCompletionWithError(
                operation_id=operation_id,
                identity=identity,
                operation=operation,
                status=status,
                error=SyscallError(
                    category=category,
                    code=SyscallErrorCode(f"runtime_package_{status.value}"),
                    developer=DeveloperDiagnostic(summary=summary),
                    # The installer's own report, written for the Agent.
                    agent_sentence=summary,
                    details=details,
                ),
            )
        )


def _command_name(identity: RuntimePackageIdentity) -> str:
    """The package command as the Agent called it, with its spec."""

    if identity.spec is None:
        return f"me.packages.{identity.action}()"
    return f"me.packages.{identity.action}({identity.spec!r})"
