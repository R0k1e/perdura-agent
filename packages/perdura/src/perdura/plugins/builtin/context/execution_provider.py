"""Context kernel operations reach native application ports through one provider."""

from __future__ import annotations

import posixpath
import secrets
from collections.abc import Sequence

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.context_operations import (
    DELEGATED_CONTEXT_OPERATIONS,
    ContextCaller,
    ContextFetchRequest,
    ContextHostOperation,
    parse_context_request,
    require_context_operations,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.workdir import (
    PRIVATE_DOWNLOADS_ROOT_RELATIVE,
    FileAccess,
    attachment_basename,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.host_ports import (
    KernelMethodBinding,
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.plugins.tool.download_files import DownloadDestination, StepWriteAuthority
from pydantic import TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)


_LOCAL_OPERATIONS = frozenset(
    {
        ContextHostOperation.LIST,
        ContextHostOperation.SEARCH,
        ContextHostOperation.REFERENCE,
        ContextHostOperation.SETTINGS_SCHEMA,
        ContextHostOperation.SETTINGS,
        ContextHostOperation.CONFIGURE,
        ContextHostOperation.SECRETS,
        ContextHostOperation.CANCEL,
        ContextHostOperation.PAUSE,
        ContextHostOperation.RESUME,
        ContextHostOperation.HISTORY,
        ContextHostOperation.DELIVERIES,
        ContextHostOperation.CLOSE,
        ContextHostOperation.REOPEN,
        ContextHostOperation.RENAME,
        ContextHostOperation.REVISE,
        ContextHostOperation.CANCEL_SUBSCRIPTION,
    }
)


class ContextExecutionProvider:
    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        return tuple(
            kernel_op(
                operation.value,
                KernelMethodBinding(cls._execute, operation, owner_type=cls),
                module=operation.value.rsplit(".", 1)[0],
                prepare=KernelPreparationBinding(cls._prepare, owner_type=cls),
                ceiling=SyscallCeiling.STEP
                if operation in {ContextHostOperation.CREATE, ContextHostOperation.OPEN}
                else SyscallCeiling.LOCAL
                if operation in _LOCAL_OPERATIONS
                else SyscallCeiling.SETTLE,
            )
            for operation in ContextHostOperation
            if operation not in DELEGATED_CONTEXT_OPERATIONS
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def _prepare(
        self,
        arguments: JsonObject,
        context: StepKernelCtx,
    ) -> PreparedEffectPort:
        operation = ContextHostOperation(str(context.request.name))
        native = require_context_operations(context)
        request = parse_context_request(
            operation, _JSON_OBJECT.validate_python(arguments)
        )
        caller = ContextCaller(
            context_id=native.context_id,
            run_id=native.run_id,
            operation_id=native.operation_id,
        )
        prepared = await native.context_operations.prepare(
            operation, request, caller=caller, ctx=context
        )
        if not isinstance(request, ContextFetchRequest):
            return prepared
        try:
            return await self._prepare_fetch(
                prepared, request, caller=caller, context=context
            )
        except BaseException:
            prepared.close()
            raise

    async def _prepare_fetch(
        self,
        prepared: PreparedEffectPort,
        request: ContextFetchRequest,
        *,
        caller: ContextCaller,
        context: StepKernelCtx,
    ) -> PreparedEffectPort:
        """Copy one delivery into the caller's own Files root as a Host download."""

        native = require_context_operations(context)
        delivered = await native.context_operations.delivered_file(
            caller, request, preparation=True
        )
        if request.to is None:
            directory = str(context.private_root / PRIVATE_DOWNLOADS_ROOT_RELATIVE)
            name = delivered.name
        elif request.to.endswith("/"):
            directory, name = request.to.rstrip("/") or "/", delivered.name
        else:
            directory, name = posixpath.split(request.to)
        if not posixpath.isabs(directory) or not name:
            raise ValueError(
                "fetch: to must be an absolute file path under me.workspace, "
                "me.userdir or me.agentdir, or end with / to name a directory"
            )
        filename = attachment_basename(name)
        destination = await DownloadDestination.prepare(directory, context)

        async def execute(command: ContextFetchRequest, current: StepKernelCtx) -> str:
            return await self._execute_fetch(command, destination, filename, current)

        try:
            return PreparedEffect(
                provider_input=request,
                _execute=execute,
                requirements=(*prepared.requirements, destination.requirement),
                ownership=(*prepared.ownership, *context.filesystem_ownership),
                refusal_aliases=destination.refusal_aliases(),
                _close=destination.close,
            )
        except BaseException:
            destination.close()
            raise

    async def _execute_fetch(
        self,
        request: ContextFetchRequest,
        destination: DownloadDestination,
        filename: str,
        context: StepKernelCtx,
    ) -> str:
        native = require_context_operations(context)
        delivered = await native.context_operations.delivered_file(
            ContextCaller(
                context_id=native.context_id,
                run_id=native.run_id,
                operation_id=native.operation_id,
            ),
            request,
            preparation=False,
        )
        if delivered.content is None:
            raise RuntimeError("A fetched delivery carries its stored bytes")
        authority = StepWriteAuthority(context)
        directory = await destination.acquire(context)
        try:
            saved = await directory.reserve(filename, authority)
            try:
                stage = await saved.stage(secrets.token_hex(8), authority)
                try:
                    async with authority.admit_filesystem_route(
                        stage.target, required_access=FileAccess.READ_WRITE
                    ):
                        stage.stream.write(delivered.content)
                    await stage.commit(authority)
                finally:
                    stage.close()
            finally:
                saved.close()
        finally:
            directory.close()
        return str(saved.path)

    async def shutdown(self) -> None:
        return None

    async def _execute(
        self,
        operation: ContextHostOperation,
        arguments: dict[str, object],
        context: StepKernelCtx,
    ) -> object:
        raise RuntimeError("Context operations execute only their prepared effect")
