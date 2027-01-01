"""Read the code of a CodeRun and the result behind a Handle."""

from dataclasses import dataclass
from functools import partial
from math import isfinite

import anyio
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.operation_names import OperationOperation
from perdura.abi.execution.run_owned_operations import RunOperation
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
)
from perdura.abi.execution.syscall_budget import outside_the_syscall_ceiling
from perdura.abi.json import (
    JsonObject,
    JsonValue,
)
from perdura.abi.plugin.host_ports import (
    PreparedEffect,
    PreparedEffectPort,
)
from perdura.abi.plugin.permission import (
    PermissionLevel,
    PermissionRequirement,
    RuntimeResourcePermissionObject,
)
from perdura.abi.tool.handle_ready import (
    HandlePublicIdentity,
)
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextLogAdvanceSubscription,
)
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.kernel.context.code_run_state import CodeRunId, CodeRunRecord
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.rows import (
    CODE_RUN_ARCHIVE,
    CODE_RUN_RECORD,
    OPERATION,
)
from perdura.kernel.context.submitted_code import code_of
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.handle_state import operation_handle_state
from perdura.kernel.operation.records import (
    NativeOperationRecord,
    project_operation_result,
)
from perdura.kernel.operation.result_read import operation_result_was_read
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OperationId,
)
from pydantic import BaseModel, ConfigDict, TypeAdapter

_HANDLE_PUBLIC_IDENTITY = TypeAdapter(HandlePublicIdentity)


class _PreparedCanonicalCode(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call_operation_id: OperationId
    code_run_id: CodeRunId
    defined_at: MessageId | None = None


class _PreparedOperationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call_operation_id: OperationId
    operation: OperationOperation
    operation_id: OperationId
    owner_context_id: ContextId
    settle_seconds: float | None


@dataclass(frozen=True)
class OperationReads:
    call: RecordedCall

    async def prepare(
        self,
        operation: OperationOperation | RunOperation,
        arguments: JsonObject,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        if (
            ctx.context_id != self.call.context_id
            or ctx.run_id is not None
            or ctx.operation_id != self.call.operation_id
            or ctx.step_id is not None
            or ctx.instance_id != LOCAL_INSTANCE_ID
        ):
            raise ContextAccessDenied("Operation preparation has another caller")
        async with self.call.coordinator.hold():
            state = await self.call.validate(operation.value, arguments)
            if operation is RunOperation.CANONICAL_CODE:
                code = await self._prepare_canonical_code_held(arguments)
                read = self.call.context_read_requirement()

                async def read_code(
                    prepared: _PreparedCanonicalCode, _execution: StepKernelCtx
                ) -> JsonValue:
                    return await self._read_canonical_code(prepared)

                return PreparedEffect(
                    provider_input=code,
                    _execute=read_code,
                    requirements=(read,),
                    ownership=(read,),
                )
            result = await self._prepare_operation_result_held(
                state, arguments, operation
            )
            read = self._operation_result_requirement(result)
            context_read = self.call.context_read_requirement()

        async def read_result(
            prepared: _PreparedOperationResult, _execution: StepKernelCtx
        ) -> JsonValue:
            return await self._read_operation_result(prepared)

        return PreparedEffect(
            provider_input=result,
            _execute=read_result,
            requirements=(context_read, read),
            ownership=(context_read, read),
        )

    async def _prepare_canonical_code_held(
        self, arguments: JsonObject
    ) -> _PreparedCanonicalCode:
        self.call.coordinator.require_held()
        # The field names the claim of the code that is asked for.
        identity = arguments.get("step_id")
        if not isinstance(identity, str) or not identity.strip():
            raise ValueError("run.canonical_code requires a Step identity")
        created = arguments.get("created_step_id")
        if created is not None and (
            not isinstance(created, str) or not created.strip()
        ):
            raise ValueError("run.canonical_code requires a valid defining identity")
        await self.call.may_read_context_held("Read the actual Context code metadata")
        record = await self.call.read(
            partial(_code_run_named, identity=identity.strip())
        )
        if record is None:
            raise ValueError("run.canonical_code: this Context ran no such code")
        return _PreparedCanonicalCode(
            call_operation_id=self.call.operation_id,
            code_run_id=record.code_run_id,
            defined_at=None if created is None else MessageId(created.strip()),
        )

    async def _read_canonical_code(self, prepared: _PreparedCanonicalCode) -> JsonValue:
        async with self.call.coordinator.hold():
            await self._validate_prepared_read_source(
                prepared.call_operation_id, RunOperation.CANONICAL_CODE.value
            )
            await self.call.may_read_context_held("Read the prepared Context code")
            record, archived, defining = await self.call.read(
                lambda rows: (
                    rows.get(CODE_RUN_RECORD, str(prepared.code_run_id)),
                    rows.get(CODE_RUN_ARCHIVE, str(prepared.code_run_id)),
                    None
                    if prepared.defined_at is None
                    else _code_run_named(rows, identity=str(prepared.defined_at)),
                )
            )
            if record is None:
                raise ContextAccessDenied("The prepared source is absent")
            if prepared.defined_at is not None and defining is None:
                raise ContextAccessDenied("The defining source is absent")
            code = (
                await self.call.read(partial(code_of, code_run_id=record.code_run_id))
                if archived is None
                else archived.code
            )
            return {
                "code_run_id": str(record.code_run_id),
                "title": record.title,
                "canonical_code": code,
                **(
                    {}
                    if defining is None
                    else {
                        "defined_at": {
                            "code_run_id": str(defining.code_run_id),
                            "title": defining.title,
                        }
                    }
                ),
            }

    async def _validate_prepared_read_source(
        self, operation_id: OperationId, name: str
    ) -> ContextNow:
        self.call.coordinator.require_held()
        state = await self.call.live_held()
        source = await self.call.read(self.call.recorded)
        if operation_id != self.call.operation_id or str(source.request.name) != name:
            raise ContextAccessDenied(
                "Prepared read belongs to another source operation"
            )
        return state

    async def _prepare_operation_result_held(
        self, state: ContextNow, arguments: JsonObject, operation: OperationOperation
    ) -> _PreparedOperationResult:
        self.call.coordinator.require_held()
        identity = arguments.get("operation_id")
        if not isinstance(identity, str) or not identity.strip():
            raise ValueError("Operation result read requires an operation identity")
        if any(
            arguments.get(field) is not None
            for field in (
                "result_owner_context_id",
                "result_owner_run_id",
                "result_source_operation_id",
            )
        ):
            raise ContextAccessDenied(
                "A Handle another Context returned has no readable result"
            )
        await self.call.may_read_context_held("Read the actual Handle owner metadata")
        prepared = _PreparedOperationResult(
            call_operation_id=self.call.operation_id,
            operation=operation,
            operation_id=OperationId(identity.strip()),
            owner_context_id=self.call.context_id,
            settle_seconds=(
                0.0
                if operation is OperationOperation.STATE_READ
                else _settle_seconds(arguments)
            ),
        )
        await self._operation_result_target_held(state, prepared)
        return prepared

    @staticmethod
    def _operation_result_requirement(
        prepared: _PreparedOperationResult,
    ) -> PermissionRequirement:
        return PermissionRequirement(
            object=RuntimeResourcePermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                context_id=prepared.owner_context_id,
                resource_kind="operation",
                resource_identity=str(prepared.operation_id),
            ),
            level=PermissionLevel.READ,
        )

    async def _operation_result_target_held(
        self, state: ContextNow, prepared: _PreparedOperationResult
    ) -> NativeOperationRecord:
        self.call.coordinator.require_held()
        if prepared.owner_context_id != self.call.context_id:
            raise ContextAccessDenied(
                "Foreign Handle has no recorded returned provenance"
            )
        record, source = await self.call.read(
            partial(_handle_and_source, operation_id=prepared.operation_id)
        )
        if record is None or record.context_id != self.call.context_id:
            raise ContextAccessDenied(
                "Operation result is outside the exact returned Handle owner"
            )
        if (
            prepared.operation is OperationOperation.STATE_READ
            and record.authorization is not None
            and isinstance(record.origin, CodeRunOperationOrigin)
        ):
            # A call a person was asked about gives its Handle only later.
            return record
        await self._require_result_handle_availability_held(state, record, source)
        return record

    async def _require_result_handle_availability_held(
        self,
        state: ContextNow,
        record: NativeOperationRecord,
        source: NativeOperationRecord | None,
    ) -> None:
        """Refuse a result whose producer or reader is not this Agent's.

        `source` is the call that returned the Handle, None when it is none.
        A result stays readable once the Plugin that produced it is off.
        """

        self.call.coordinator.require_held()
        queries = self.call.configurations
        if not isinstance(record.origin, CodeRunOperationOrigin):
            raise ContextAccessDenied("Handle result has no admitted owner runtime")
        configuration = await queries.configuration_for_held(state)
        registry = queries.runtime_for(configuration).registry
        if source is None or (source.context_id, source.origin) != (
            record.context_id,
            record.origin,
        ):
            raise ContextAccessDenied("Operation is not a Host-produced result Handle")
        try:
            spec = registry.resolve_produced_handle_spec(str(source.request.name))
            if spec is None:
                return
            arguments = record.request.arguments
            if (
                source is not record
                and isinstance(arguments, dict)
                and "identity" in arguments
            ):
                identity = _HANDLE_PUBLIC_IDENTITY.validate_python(
                    arguments["identity"]
                )
                if registry.resolve_native_handle_spec(identity.kind) != spec:
                    raise ContextAccessDenied(
                        "Host Handle identity differs from its declared producer"
                    )
        except (LookupError, ValueError) as error:
            raise ContextAccessDenied(
                "Host Handle has no exact registered producer contract"
            ) from error
        reader = spec.result_reader()
        if reader is None or not all(
            condition.allows(
                configuration.layer,
                caller=self.call.context_id,
                target=record.context_id,
            )
            for condition in (spec.availability, reader.availability)
        ):
            raise ContextAccessDenied(
                "Handle result is not available to this caller and actual owner"
            )

    async def _authorized_operation_result_held(
        self, prepared: _PreparedOperationResult
    ) -> NativeOperationRecord:
        state = await self._validate_prepared_read_source(
            prepared.call_operation_id, prepared.operation.value
        )
        await self.call.may_read_context_held("Read the actual Handle owner metadata")
        record = await self._operation_result_target_held(state, prepared)
        read = self._operation_result_requirement(prepared)
        await self.call.require_permissions_held(
            (read,),
            ownership=(read,),
            reason="Read the exact owned or returned Handle operation result",
        )
        return record

    async def _read_operation_result(
        self, prepared: _PreparedOperationResult
    ) -> JsonValue:
        async with self.call.coordinator.hold():
            record = await self._authorized_operation_result_held(prepared)
            if prepared.operation is OperationOperation.STATE_READ:
                read = await self.call.read(
                    lambda rows: operation_result_was_read(
                        rows, str(record.operation_id)
                    )
                )
                return operation_handle_state(
                    record, read=read, observed_at=self.call.clock()
                ).model_dump(mode="json")
            if record.outcome is not None or prepared.settle_seconds == 0:
                return project_operation_result(record)
            # The settle window runs from the operation's dispatch, so Handles
            # read in one block share it instead of each waiting a full window.
            settle_seconds = prepared.settle_seconds
            if settle_seconds is not None:
                settle_seconds = max(
                    0.0, settle_seconds - (self.call.clock() - record.requested_at)
                )
        if settle_seconds == 0:
            async with self.call.coordinator.hold():
                record = await self._authorized_operation_result_held(prepared)
                return project_operation_result(record)
        subscription = self.call.contexts.subscribe(prepared.owner_context_id)
        try:
            if prepared.settle_seconds is None:
                await self._wait_for_operation(prepared, subscription)
            else:
                with anyio.move_on_after(settle_seconds):
                    await self._wait_for_operation(prepared, subscription)
        finally:
            with anyio.CancelScope(shield=True):
                await subscription.aclose()
        async with self.call.coordinator.hold():
            # Waiting freezes no grant: recheck provenance and current NONE
            # before projecting or copying the actual returned value bytes.
            record = await self._authorized_operation_result_held(prepared)
            return project_operation_result(record)

    async def _wait_for_operation(
        self,
        prepared: _PreparedOperationResult,
        subscription: ContextLogAdvanceSubscription,
    ) -> None:
        """Wait until the work ended: its time is not the time of reading it."""

        while True:
            async with self.call.coordinator.hold():
                record = await self._authorized_operation_result_held(prepared)
            if record.outcome is not None:
                return
            with outside_the_syscall_ceiling():
                await subscription.receive()


def _code_run_named(rows: RowReader, *, identity: str) -> CodeRunRecord | None:
    """The code a namespace names by its claim, or by its Step of a released build."""

    claimed = rows.where(CODE_RUN_RECORD, "claim", identity)
    return claimed[-1] if claimed else rows.get(CODE_RUN_RECORD, identity)


def _handle_and_source(
    rows: RowReader, *, operation_id: OperationId
) -> tuple[NativeOperationRecord | None, NativeOperationRecord | None]:
    """The Operation of a Handle and the call that returned the Handle."""

    record = rows.get(OPERATION, str(operation_id))
    if record is None:
        return None, None
    source_id = record.host_handle_source_operation_id
    if source_id is not None:
        source = rows.get(OPERATION, str(source_id))
        return record, None if source_id == record.operation_id else source
    return record, record if record.returned_handle else None


def _settle_seconds(arguments: JsonObject) -> float | None:
    if "settle_seconds" not in arguments:
        return 0.0
    value = arguments["settle_seconds"]
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    if not isfinite(value):
        raise ValueError("Operation settle_seconds must be finite")
    return max(0.0, float(value))
