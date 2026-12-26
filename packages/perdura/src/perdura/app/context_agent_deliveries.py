"""Read immutable results delivered by a direct child."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextFetchRequest,
    DeliveredFile,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_execution_port import (
    ContextExecutionAccess,
)
from perdura.kernel.context.rows import RESOURCE
from perdura.kernel.context.work.publications import PublishedResult, delivery_id
from perdura.kernel.context.work.result_rows import current_results, result_version
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import ContextId, MessageId
from pydantic import TypeAdapter

_JSON = TypeAdapter(JsonObject)

# A child's results are read newest first up to this many heads.
RESULT_HEAD_BOUND = 100
RESULT = "result"


class DeliveryResourceReader(Protocol):
    def content(self, record: ResourceRecord) -> bytes: ...


def _current_deliveries(
    rows: RowReader,
) -> tuple[tuple[PublishedResult, ResourceRecord], ...]:
    return tuple(
        (row.version, record)
        for row in current_results(rows, limit=RESULT_HEAD_BOUND)
        if (record := _delivered(rows, row.version)) is not None
    )


def _delivery(
    rows: RowReader, delivery: str
) -> tuple[PublishedResult, ResourceRecord] | None:
    """One delivery by the id its opener was given, current or superseded."""

    version_id = MessageId(delivery.removeprefix("result:"))
    if delivery != delivery_id(version_id):
        return None
    found = result_version(rows, version_id)
    record = None if found is None else _delivered(rows, found.version)
    return None if found is None or record is None else (found.version, record)


def _delivered(rows: RowReader, version: PublishedResult) -> ResourceRecord | None:
    return rows.get(RESOURCE, str(version.file.resource.resource_id))


class ContextAgentDeliveries:
    def __init__(
        self,
        *,
        access: ContextExecutionAccess,
        coordinator: ContextAdmissionCoordinator,
        resources: Callable[[ContextId], DeliveryResourceReader],
    ) -> None:
        self._access = access
        self._coordinator = coordinator
        self._resources = resources

    async def deliveries(
        self, caller: ContextCaller, *, context_id: ContextId, arguments: JsonObject
    ) -> JsonObject:
        async with self._coordinator.hold():
            await self._access.validate_call(
                caller, ContextHostOperation.DELIVERIES, arguments
            )
            await self._require_child(caller, context_id, preparation=False)
            delivered = await self._access.read(context_id, _current_deliveries)
            items: list[JsonObject] = [
                {
                    "id": delivery_id(version.ref.version_id),
                    "kind": RESULT,
                    "name": version.ref.name,
                    "media_type": str(record.media_type),
                    "size": int(record.size),
                    "delivered_at": float(version.occurred_at),
                }
                for version, record in delivered
            ]
            return _JSON.validate_python({"items": items})

    async def file(
        self,
        caller: ContextCaller,
        request: ContextFetchRequest,
        *,
        preparation: bool,
    ) -> DeliveredFile:
        async with self._coordinator.hold():
            arguments = _JSON.validate_python(
                request.model_dump(mode="json", exclude_unset=True)
            )
            if preparation:
                await self._access.validate_preparation(
                    caller, ContextHostOperation.FETCH, arguments
                )
            else:
                await self._access.validate_call(
                    caller, ContextHostOperation.FETCH, arguments
                )
            await self._require_child(
                caller, request.context_id, preparation=preparation
            )
            chosen = await self._access.read(
                request.context_id, lambda rows: _delivery(rows, request.delivery)
            )
            if chosen is None:
                raise LookupError(
                    "This Agent has no such delivery; list them with deliveries()"
                )
            version, record = chosen
            return DeliveredFile(
                name=version.ref.name,
                media_type=str(record.media_type),
                size=int(record.size),
                content=None
                if preparation
                else self._resources(request.context_id).content(record),
            )

    async def _require_child(
        self, caller: ContextCaller, context_id: ContextId, *, preparation: bool
    ) -> None:
        read = self._access.preparation_target if preparation else self._access.target
        child = await read(caller, context_id, FileAccess.READ_ONLY)
        if child.record.parent_context_id != caller.context_id:
            raise ContextAccessDenied(
                "Only the Agent that opened a workspace reads what it delivered"
            )
