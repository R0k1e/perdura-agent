"""Publish existing immutable resources and attach explicitly authorized links."""

from contextlib import AbstractAsyncContextManager
from typing import Protocol

from perdura.abi.context_reference import ExportedResource, ReferenceRecord
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    MutationCallContext,
    boundary_result,
    boundary_result_passthrough,
)
from perdura.app.context_export_reads import ContextExportReads
from perdura.contracts.dashboard.context_exports import (
    AttachContextReferenceRequest,
    DashboardContextExportsView,
    DashboardContextReferenceView,
    PublishContextExportRequest,
)
from perdura.kernel.context.export_commands import (
    ATTACH_CONTEXT_REFERENCE,
    PUBLISH_CONTEXT_EXPORT,
    UNLINK_CONTEXT_REFERENCE,
    AttachContextReference,
    PublishContextExport,
    UnlinkContextReference,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from returns.result import Result


def _reference_view(reference: ReferenceRecord) -> DashboardContextReferenceView:
    return DashboardContextReferenceView(
        reference_id=reference.reference_id,
        owner_context_id=reference.owner_context_id,
        source_context_id=reference.source_context_id,
        export_id=reference.export_id,
        mode=reference.mode,
        version=reference.version,
        label=reference.label,
        origin_context_id=reference.origin_context_id,
        origin_inference_id=None
        if reference.origin_run_id is None
        else InferenceAddress(str(reference.origin_run_id)),
    )


class ContextExportsRuntime(Protocol):
    def hold(self) -> AbstractAsyncContextManager[None]: ...
    async def snapshot(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...
    async def require_context_access_held(self, context_id: ContextId) -> None: ...
    async def submit(
        self, call_context: MutationCallContext, context_id: ContextId, command: Command
    ) -> AppendReceipt: ...
    async def read_command_receipt(
        self,
        call_context: BoundaryCallContext,
        context_id: ContextId,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None: ...
    def command_time(self) -> OccurredAt: ...


class ContextExportsApplicationService(Protocol):
    async def read(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardContextExportsView, BoundaryError]: ...
    async def publish(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request: PublishContextExportRequest,
    ) -> Result[DashboardContextExportsView, BoundaryError]: ...
    async def attach(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request: AttachContextReferenceRequest,
    ) -> Result[DashboardContextReferenceView, BoundaryError]: ...
    async def unlink(
        self, call: MutationCallContext, context_id: ContextId, reference_id: MessageId
    ) -> Result[DashboardContextExportsView, BoundaryError]: ...
    async def preview(
        self, call: BoundaryCallContext, context_id: ContextId, reference_id: MessageId
    ) -> Result[ExportedResource, BoundaryError]: ...


class ContextExports:
    def __init__(
        self, runtime: ContextExportsRuntime, *, exports: ContextExportReads
    ) -> None:
        self._runtime = runtime
        self._exports = exports

    async def read(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardContextExportsView, BoundaryError]:
        async def operation() -> DashboardContextExportsView:
            async with self._runtime.hold():
                state = await self._runtime.snapshot(call, context_id)
                exports = tuple(
                    [
                        await self._exports.resolve_version_held(
                            context_id, item.export_id, item.version, grantee=context_id
                        )
                        for item in state.resources.export_heads
                    ]
                )
                return DashboardContextExportsView(
                    context_id=context_id,
                    exports=exports,
                    references=tuple(
                        _reference_view(reference) for reference in state.references
                    ),
                )

        return await boundary_result(operation)

    async def publish(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request: PublishContextExportRequest,
    ) -> Result[DashboardContextExportsView, BoundaryError]:
        async def operation() -> Result[DashboardContextExportsView, BoundaryError]:
            command_id = derive_ingress_command_id(
                call.idempotency_key, PUBLISH_CONTEXT_EXPORT
            )
            async with self._runtime.hold():
                await self._runtime.snapshot(call.call, context_id)
                await self._runtime.submit(
                    call,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=PUBLISH_CONTEXT_EXPORT,
                        data=PublishContextExport(
                            context_id=context_id,
                            **request.model_dump(),
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=self._runtime.command_time(),
                            source=_source(),
                        ),
                    ),
                )
            return await self.read(call.call, context_id)

        return await boundary_result_passthrough(operation)

    async def attach(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request: AttachContextReferenceRequest,
    ) -> Result[DashboardContextReferenceView, BoundaryError]:
        async def operation() -> DashboardContextReferenceView:
            command_id = derive_ingress_command_id(
                call.idempotency_key, ATTACH_CONTEXT_REFERENCE
            )
            reference = ReferenceRecord(
                reference_id=derive_message_id(command_id, 0),
                owner_context_id=context_id,
                **request.model_dump(),
            )
            async with self._runtime.hold():
                await self._runtime.snapshot(call.call, context_id)
                if (
                    await self._runtime.read_command_receipt(
                        call.call, context_id, command_id
                    )
                    is None
                ):
                    await self._runtime.require_context_access_held(context_id)
                    await self._exports.resolve_held(reference)
                await self._runtime.submit(
                    call,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=ATTACH_CONTEXT_REFERENCE,
                        data=AttachContextReference(
                            reference=reference,
                            message_id=reference.reference_id,
                            occurred_at=self._runtime.command_time(),
                            source=_source(),
                        ),
                    ),
                )
            return _reference_view(reference)

        return await boundary_result(operation)

    async def unlink(
        self, call: MutationCallContext, context_id: ContextId, reference_id: MessageId
    ) -> Result[DashboardContextExportsView, BoundaryError]:
        async def operation() -> Result[DashboardContextExportsView, BoundaryError]:
            command_id = derive_ingress_command_id(
                call.idempotency_key, UNLINK_CONTEXT_REFERENCE
            )
            async with self._runtime.hold():
                await self._runtime.snapshot(call.call, context_id)
                await self._runtime.submit(
                    call,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=UNLINK_CONTEXT_REFERENCE,
                        data=UnlinkContextReference(
                            context_id=context_id,
                            reference_id=reference_id,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=self._runtime.command_time(),
                            source=_source(),
                        ),
                    ),
                )
            return await self.read(call.call, context_id)

        return await boundary_result_passthrough(operation)

    async def preview(
        self, call: BoundaryCallContext, context_id: ContextId, reference_id: MessageId
    ) -> Result[ExportedResource, BoundaryError]:
        async def operation() -> ExportedResource:
            async with self._runtime.hold():
                state = await self._runtime.snapshot(call, context_id)
                reference = next(
                    (
                        item
                        for item in state.references
                        if item.reference_id == reference_id
                    ),
                    None,
                )
                if reference is None:
                    raise LookupError("Context reference is not attached")
                return (await self._exports.resolve_held(reference)).export

        return await boundary_result(operation)


def _source() -> RuntimeMessageSource:
    return RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("operator-context-exports"),
    )
