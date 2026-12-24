"""An export and a reference to it are read by key from the rows of their Context."""

from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from helpers.context_store import CONTEXT, SOURCE, ContextStore, open_context_store
from helpers.work_rows import resource
from perdura.abi.context import ReferenceMode
from perdura.abi.context_reference import ReferenceRecord, ResolvedReference
from perdura.abi.context_resources import (
    ContextGrantExtent,
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.reference_input import (
    StepReferenceAvailable,
    StepReferenceUnavailable,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_export_reads import ContextExportReads
from perdura.app.context_reference_delivery import ContextReferenceDelivery
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.kernel.context.export_commands import (
    CONTEXT_RESOURCE_EXPORTED,
    ContextResourceExported,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.resource.models import ResourceExportHead
from perdura.primitive.identities import (
    ContextId,
    ExportId,
    MessageId,
    OccurredAt,
    ResourceId,
)

READER = ContextId("context-2")
EXPORT = ExportId("report")
BODY = "the report"


class _Bytes:
    async def read(self, resource_id: ResourceId) -> bytes:
        assert resource_id == "r1"
        return BODY.encode()


class _Contexts:
    """Two real stores behind the port the application uses."""

    def __init__(self, stores: dict[ContextId, ContextStore]) -> None:
        self._stores = stores

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self._stores[context_id].log.read_rows(
            lambda store, position: question(ContextRows(store, position))
        )

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        return await self._stores[context_id].log.get(message_id)

    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService:
        assert context_id == CONTEXT
        return cast("ResourceApplicationService", _Bytes())


def _publishes(tx: ContextTransaction) -> None:
    tx.fact(
        MessageId("published"),
        CONTEXT_RESOURCE_EXPORTED,
        ContextResourceExported(
            context_id=CONTEXT,
            export_id=EXPORT,
            resource_id=ResourceId("r1"),
            label="Report",
        ),
        at=OccurredAt(2.0),
        source=SOURCE,
    )
    tx.put(
        resource("r1", body=BODY),
        ResourceExportHead(
            export_id=EXPORT, version=MessageId("published"), label="Report"
        ),
    )


def _reference(name: str) -> ReferenceRecord:
    return ReferenceRecord(
        reference_id=MessageId(name),
        owner_context_id=READER,
        source_context_id=CONTEXT,
        export_id=EXPORT,
        mode=ReferenceMode.LIVE,
        version=None,
        label="Report",
    )


async def test_an_export_is_read_only_while_its_source_grants_it(
    tmp_path: Path,
) -> None:
    source = await open_context_store(tmp_path / "source.db")
    reader = await open_context_store(tmp_path / "reader.db", _reference("link"))
    contexts = _Contexts({CONTEXT: source, READER: reader})
    coordinator = ContextAdmissionCoordinator()
    exports = ContextExportReads(port=contexts, coordinator=coordinator)
    written: list[bytes] = []

    async def deliver(
        *,
        context_id: ContextId,
        delivery: str,
        reference: ResolvedReference,
        content: bytes,
    ) -> StepReferenceAvailable:
        assert (context_id, delivery) == (READER, "published")
        written.append(content)
        return cast("StepReferenceAvailable", reference)

    delivery = ContextReferenceDelivery(
        contexts=contexts, exports=exports, inputs=deliver
    )

    async with coordinator.hold():
        with pytest.raises(ContextAccessDenied):
            await exports.resolve_version_held(CONTEXT, EXPORT, None, grantee=READER)
        with pytest.raises(LookupError, match="not published"):
            await exports.resolve_version_held(CONTEXT, EXPORT, None, grantee=CONTEXT)
        await source.step(_publishes)
        (refused,) = await delivery.deliver_held(
            READER, delivery=lambda item: item.export.version
        )
        assert isinstance(refused, StepReferenceUnavailable)

        await source.step(
            lambda tx: tx.put(
                ContextResourceGrant(
                    resource=SharedContextResource.EXPORT,
                    audience=ResourceAudience.CONTEXT,
                    grantee_context_id=READER,
                    export_id=EXPORT,
                    access=FileAccess.READ_ONLY,
                    extent=ContextGrantExtent.NODE,
                )
            )
        )
        await delivery.deliver_held(READER, delivery=lambda item: item.export.version)
    assert written == [BODY.encode()]
    for store in (source, reader):
        await store.log.close()
