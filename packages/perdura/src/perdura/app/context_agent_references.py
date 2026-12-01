"""Attach a Step's explicit source export using canonical reference commands."""

from collections.abc import Callable

from perdura.abi.context import ReferenceMode
from perdura.abi.context_reference import ReferenceRecord
from perdura.abi.execution.context_operations import ContextCaller, ContextHostOperation
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.message import (
    EndpointMessageSource,
    MessageSourceKind,
    require_closed_frozen_model_instance,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_execution_port import (
    ContextExecutionAccess,
    ContextExecutionMessages,
)
from perdura.app.context_export_reads import ContextExportReads
from perdura.kernel.context.export_commands import (
    ATTACH_CONTEXT_REFERENCE,
    CONTEXT_REFERENCE_ATTACHED,
    AttachContextReference,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    ExportId,
    MessageId,
    OccurredAt,
)


class ContextAgentReferences:
    def __init__(
        self,
        *,
        access: ContextExecutionAccess,
        coordinator: ContextAdmissionCoordinator,
        exports: ContextExportReads,
        messages: ContextExecutionMessages,
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._access = access
        self._coordinator = coordinator
        self._exports = exports
        self._messages = messages
        self._clock = clock

    async def attach(
        self,
        caller: ContextCaller,
        *,
        context_id: ContextId,
        source_context_id: ContextId,
        export_id: ExportId,
        mode: ReferenceMode,
        version: MessageId | None,
    ) -> ReferenceRecord:
        command_id = CommandId(
            derive_intent_digest(
                "context.agent.reference", caller.model_dump_json(), str(context_id)
            )
        )
        reference_id = derive_message_id(command_id, 0)
        async with self._coordinator.hold():
            source = await self._access.validate_call(
                caller,
                ContextHostOperation.REFERENCE,
                {
                    "context_id": context_id,
                    "source_context_id": source_context_id,
                    "export_id": export_id,
                    "mode": mode.value,
                    "version": version,
                },
            )
            await self._access.target(caller, context_id, FileAccess.READ_WRITE)
            receipt = await self._access.read_target_command_receipt(
                caller, context_id, command_id
            )
            if receipt is None:
                publication = await self._exports.resolve_version_held(
                    source_context_id, export_id, version, grantee=context_id
                )
                reference = ReferenceRecord(
                    reference_id=reference_id,
                    owner_context_id=context_id,
                    source_context_id=source_context_id,
                    export_id=export_id,
                    mode=mode,
                    version=version,
                    label=publication.label,
                    origin_context_id=caller.context_id,
                    origin_run_id=caller.run_id,
                )
            else:
                positioned = await self._messages.get_message(context_id, reference_id)
                if (
                    positioned is None
                    or positioned[2].meta.name != CONTEXT_REFERENCE_ATTACHED
                ):
                    raise ValueError(
                        "Reference receipt lacks its actual attachment fact"
                    )
                reference = require_closed_frozen_model_instance(
                    positioned[2].data,
                    model_type=ReferenceRecord,
                    location="context.agent.reference.retry",
                )
                if (
                    reference.owner_context_id,
                    reference.source_context_id,
                    reference.export_id,
                    reference.mode,
                    reference.version,
                    reference.origin_context_id,
                    reference.origin_run_id,
                ) != (
                    context_id,
                    source_context_id,
                    export_id,
                    mode,
                    version,
                    caller.context_id,
                    caller.run_id,
                ):
                    raise ValueError(
                        "Reference retry changed its original attachment intent"
                    )
            await self._access.submit_target(
                caller,
                context_id,
                Command(
                    command_id=command_id,
                    name=ATTACH_CONTEXT_REFERENCE,
                    data=AttachContextReference(
                        reference=reference,
                        message_id=reference_id,
                        occurred_at=self._clock(),
                        source=EndpointMessageSource(
                            kind=MessageSourceKind.ENDPOINT,
                            endpoint_id=source.run(
                                caller.run_id
                            ).responsible_endpoint_id,
                        ),
                    ),
                ),
            )
            return reference
