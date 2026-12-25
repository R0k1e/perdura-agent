"""Run an admitted App command on the native Context shell lifecycle."""

import os
from pathlib import Path

import anyio
from loguru import logger
from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.expected_failure import build_syscall_error
from perdura.abi.execution.handle_work import EffectEntry
from perdura.abi.execution.permission_failure import permission_failure
from perdura.abi.execution.syscall import (
    AppPortOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.plugin.shell_runtime import ShellReceiverReleaseUncertain
from perdura.abi.tool.handle_ready import ShellInvocationIdentity
from perdura.app.app_command_ports import (
    AppPortProblem,
    AppPortProblemCode,
    AppRequestTooLarge,
    AppShellInvocation,
    AppShellOutput,
    app_command_busy,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_applications import effective_context_applications
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.recorded_operation import lost_outcome_error
from perdura.infra.persistence.context.layout import context_app_data_dir
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.effects.running import (
    EffectCall,
    EffectRow,
    HandedOver,
    RunningEffects,
)
from perdura.infra.runtime.execution.context_shell_executor import (
    ContextShellExecutor,
)
from perdura.infra.runtime.execution.subscription_shell_launch import (
    AppConfinementUnavailable,
)
from perdura.kernel.context.app_shell import (
    app_shell_identity,
    app_shell_operation_id,
    app_shell_request,
    binding_for_app_origin,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.rows import OPERATION, context_of
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    RecordOperation,
    RecordSyscallRequest,
)
from perdura.primitive.identities import CommandId, ContextId, OperationId, PluginName
from returns.result import Failure, Result, Success


class AppShellExecutor:
    def __init__(
        self,
        *,
        runtime: ContextHostRuntime,
        coordinator: ContextAdmissionCoordinator,
        configurations: ContextRuntimeQueries,
        shell: ContextShellExecutor,
        running: RunningEffects,
        instance_root: Path,
    ) -> None:
        self._runtime = runtime
        self._coordinator = coordinator
        self._configurations = configurations
        self._shell = shell
        self._running = running
        self._instance_root = instance_root
        self._active: dict[tuple[ContextId, PluginName], OperationId] = {}

    def owns_operation(self, operation_id: OperationId) -> bool:
        return operation_id in self._active.values()

    async def run_one_invocation(
        self, invocation: AppShellInvocation
    ) -> Result[AppShellOutput, AppPortProblem]:
        origin = invocation.origin
        context_id = origin.context_id
        operation_id = app_shell_operation_id(origin)
        slot = None
        try:
            with anyio.CancelScope(shield=True):
                async with self._coordinator.hold():
                    state = await self._runtime.snapshot(context_id)
                    lineage = await self._configurations.lineage_for_held(state)
                    binding = binding_for_app_origin(lineage, origin)
                    if binding is None:
                        raise OperationRefused(
                            "The App activation changed before admission."
                        )
                    configuration = await self._configurations.configuration_for_held(
                        state
                    )
                    candidate_slot = (
                        configuration.workspace_id or context_id,
                        origin.name,
                    )
                    if candidate_slot in self._active:
                        return app_command_busy()
                    self._active[candidate_slot] = operation_id
                    slot = candidate_slot
                    view = self._configurations.runtime_for(configuration)
                    app = next(
                        (
                            app
                            for app in effective_context_applications(
                                view.registry,
                                context_id=context_id,
                                configuration=configuration,
                            )
                            if app.binding == binding
                        ),
                        None,
                    )
                    command_app = (
                        None if app is None else app.registration.view.command_app
                    )
                    if (
                        command_app is None
                        or invocation.command.name != origin.port_name
                        or invocation.command not in command_app.commands
                    ):
                        raise OperationRefused(
                            "The App command changed before admission."
                        )
                    member = invocation.command.script
                    script = (
                        None if member is None else view.package(binding).root / member
                    )
                    data_dir = context_app_data_dir(
                        self._instance_root, context_id, origin.name
                    )
                    call = invocation.bind_placement(data_dir=data_dir, script=script)
                    _ensure_app_data_directory(data_dir)
                    identity = app_shell_identity(origin, call.command)
                    await self._record_request(origin, operation_id, identity, lineage)

            def require_unstarted() -> None:
                record, paused = self._runtime.contexts.read_at_once(
                    context_id,
                    lambda rows: (
                        rows.get(OPERATION, str(operation_id)),
                        context_of(rows).paused,
                    ),
                )
                if (
                    record is None
                    or record.phase is not OperationPhase.REQUEST_COMMITTED
                    or record.origin != origin
                    or not any(
                        selected.binding == binding
                        and selected.origin.context_id == origin.declaring_context_id
                        for selected in self._configurations.resident_configuration(
                            context_id
                        ).plugins
                    )
                    or paused
                ):
                    raise OperationRefused("The App command lost its launch authority.")

            async def body(entry: EffectEntry) -> OperationEnd:
                try:
                    return await self._shell.launch_one(
                        context_id,
                        origin,
                        operation_id,
                        identity,
                        call,
                        require_unstarted,
                        entry,
                        stdout_limit=invocation.stdout_limit,
                    )
                except (anyio.get_cancelled_exc_class(), ShellReceiverReleaseUncertain):
                    # Nobody can say what the command did before it was lost.
                    return OperationEnd(
                        outcome=OperationOutcome.OUTCOME_UNKNOWN,
                        error=lost_outcome_error(operation_id),
                    )
                except Exception as error:
                    return _failed_launch(error, operation_id)

            answer = await self._running.run(
                EffectCall(
                    EffectRow(
                        self._runtime.contexts,
                        context_id,
                        operation_id,
                        request=None,
                        clock=self._runtime.command_time,
                    ),
                    body,
                )
            )
            if isinstance(answer, HandedOver):
                raise TypeError("An App command answers with its end")
            return _app_result(answer)
        except ContextCommandRefused:
            # Its Context ended the row first, and says there what it knows.
            return _problem(
                AppPortProblemCode.OUTCOME_UNKNOWN,
                "The App command outcome is unknown.",
            )
        except AppRequestTooLarge:
            return _problem(
                AppPortProblemCode.REQUEST_TOO_LARGE,
                "The App command input is too large.",
            )
        except (LookupError, OperationRefused, OSError, ValueError):
            return _problem(
                AppPortProblemCode.UNAVAILABLE, "The App command is unavailable."
            )
        finally:
            if slot is not None:
                del self._active[slot]

    async def _record_request(
        self,
        origin: AppPortOperationOrigin,
        operation_id: OperationId,
        identity: ShellInvocationIdentity,
        lineage: ContextLineage,
    ) -> None:
        command_id = CommandId(f"app-shell:{origin.call_id}")
        now = self._runtime.command_time()
        await self._runtime.commands.submit_held(
            origin.context_id,
            Command(
                command_id=command_id,
                name=RECORD_OPERATION,
                data=RecordOperation(
                    operation_id=operation_id,
                    occurred_at=now,
                    request=RecordSyscallRequest(
                        context_id=origin.context_id,
                        run_id=None,
                        operation_id=operation_id,
                        origin=origin,
                        request=app_shell_request(identity),
                        app_lineage=lineage,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=now,
                        deadline_at=None,
                        host_handle_source_operation_id=None,
                    ),
                ),
            ),
            deadline=self._runtime.new_deadline(),
        )


def _failed_launch(error: Exception, operation_id: OperationId) -> OperationEnd:
    unavailable = isinstance(error, (AppConfinementUnavailable, OperationRefused))
    if not unavailable:
        logger.opt(exception=error).debug(
            "App shell launch failed; operation_id={}", operation_id
        )
    return OperationEnd(
        outcome=OperationOutcome.FAILED,
        error=permission_failure(error, operation_id=operation_id)
        or build_syscall_error(
            error,
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode(
                "command_unavailable" if unavailable else "shell_invocation_failed"
            ),
            summary="The App shell invocation could not complete",
            agent_sentence="The App command could not complete.",
            details={"exception_type": type(error).__name__},
        ),
    )


def _ensure_app_data_directory(path: Path) -> None:
    # Create only within the shared directory. Reject symlinks at each mutable
    # component, including when another workspace process changes a path.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.parent.parent, flags)
    try:
        for name in (path.parent.name, path.name):
            try:
                os.mkdir(name, mode=0o700, dir_fd=directory)
            except FileExistsError:
                pass
            child = os.open(name, flags, dir_fd=directory)
            os.close(directory)
            directory = child
    finally:
        os.close(directory)


def _problem(code: AppPortProblemCode, message: str) -> Failure[AppPortProblem]:
    return Failure(AppPortProblem(code=code, message=message))


def _app_result(end: OperationEnd) -> Result[AppShellOutput, AppPortProblem]:
    if (payload := end.error) is not None:
        if payload.category is SyscallErrorCategory.POLICY:
            code = AppPortProblemCode.PERMISSION_REFUSED
        elif payload.code == "command_unavailable":
            code = AppPortProblemCode.UNAVAILABLE
        else:
            code = {
                OperationOutcome.TIMED_OUT: AppPortProblemCode.TIMED_OUT,
                OperationOutcome.CANCELLED: AppPortProblemCode.CANCELLED,
                OperationOutcome.OUTCOME_UNKNOWN: AppPortProblemCode.OUTCOME_UNKNOWN,
            }.get(end.outcome, AppPortProblemCode.COMMAND_FAILED)
        return _problem(code, payload.agent_sentence)
    value = None if end.result is None else end.result.value
    if not isinstance(value, dict):
        raise ValueError("App shell result must be an object")
    exit_code, stdout = value.get("exit_code"), value.get("stdout")
    if not isinstance(exit_code, int) or not isinstance(stdout, str):
        raise ValueError("App shell result must contain an exit code and stdout")
    return Success(
        AppShellOutput(
            exit_code=exit_code,
            stdout=stdout.encode(),
            overflowed=value.get("stdout_overflowed") is True,
        )
    )
