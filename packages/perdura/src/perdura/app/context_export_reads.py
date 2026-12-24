"""Resolve explicit export versions without granting access through a link."""

from typing import Protocol

from perdura.abi.context import ReferenceMode
from perdura.abi.context_reference import (
    ExportedResource,
    ReferenceRecord,
    ResolvedReference,
)
from perdura.abi.context_resources import SharedContextResource
from perdura.abi.notice.message import require_closed_frozen_model_instance
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.kernel.context.export_commands import (
    CONTEXT_RESOURCE_EXPORTED,
    ContextResourceExported,
)
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.context.resource_access import context_resource_access
from perdura.kernel.context.rows import RESOURCE_EXPORT, context_record
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.resource.context_rows import registered_resource
from perdura.kernel.resource.models import ResourceExportHead
from perdura.primitive.identities import ContextId, ExportId, MessageId


class ContextExportReadPort(ContextReads, Protocol):
    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...
    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService: ...


def granted_export(
    rows: RowReader, source: ContextId, export_id: ExportId, *, grantee: ContextId
) -> ResourceExportHead:
    """The current version of one export, for a Context its source lets read it."""

    record = context_record(rows)
    if record.context_id != source:
        raise ValueError("Export source returned another Context")
    if (
        context_resource_access(
            record, grantee, SharedContextResource.EXPORT, export_id=export_id
        )
        is None
    ):
        raise ContextAccessDenied("Export requires a current explicit source grant")
    head = rows.get(RESOURCE_EXPORT, str(export_id))
    if head is None:
        raise LookupError("Export selector is not published by its source Context")
    return head


class ContextExportReads:
    def __init__(
        self, *, port: ContextExportReadPort, coordinator: ContextAdmissionCoordinator
    ) -> None:
        self._port = port
        self._coordinator = coordinator

    async def resolve_version_held(
        self,
        source_context_id: ContextId,
        export_id: ExportId,
        version: MessageId | None,
        *,
        grantee: ContextId,
    ) -> ExportedResource:
        self._coordinator.require_held()
        head = await self._port.read(
            source_context_id,
            lambda rows: granted_export(
                rows, source_context_id, export_id, grantee=grantee
            ),
        )
        selected = head.version if version is None else version
        positioned = await self._port.get_message(source_context_id, selected)
        if positioned is None or positioned[2].meta.name != CONTEXT_RESOURCE_EXPORTED:
            raise LookupError("Export version does not name a source publication")
        publication = require_closed_frozen_model_instance(
            positioned[2].data,
            model_type=ContextResourceExported,
            location="context.export.read",
        )
        if (
            publication.context_id != source_context_id
            or publication.export_id != export_id
        ):
            raise ValueError("Export version belongs to another selector or Context")
        record = await self._port.read(
            source_context_id,
            lambda rows: registered_resource(rows, publication.resource_id),
        )
        return ExportedResource(
            context_id=source_context_id,
            export_id=export_id,
            resource_id=record.resource_id,
            version=selected,
            content_digest=str(record.digest),
            label=publication.label,
        )

    async def resolve_held(self, reference: ReferenceRecord) -> ResolvedReference:
        exported = await self.resolve_version_held(
            reference.source_context_id,
            reference.export_id,
            reference.version if reference.mode is ReferenceMode.PINNED else None,
            grantee=reference.owner_context_id,
        )
        return ResolvedReference(reference=reference, export=exported)

    async def read_held(
        self, reference: ReferenceRecord, frozen: ExportedResource
    ) -> bytes:
        self._coordinator.require_held()
        if (
            reference.source_context_id != frozen.context_id
            or reference.export_id != frozen.export_id
        ):
            raise ValueError(
                "Reference bytes must use their exact admitted export binding"
            )
        current = await self.resolve_version_held(
            frozen.context_id,
            frozen.export_id,
            frozen.version,
            grantee=reference.owner_context_id,
        )
        if current != frozen:
            raise ValueError("Export source changed immutable published content")
        return await self._port.context_resource_service(frozen.context_id).read(
            frozen.resource_id
        )
