"""Read immutable results delivered by a direct child."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextFetchRequest,
    ContextHostOperation,
    DeliveredFile,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_execution_port import (
    ContextExecutionAccess,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.publications import delivery_id
from perdura.kernel.context.work.result_reads import work_results
from perdura.primitive.identities import ContextId, MessageId, ResourceId
from pydantic import TypeAdapter

_JSON = TypeAdapter(JsonObject)

# A child's results are read newest first up to this many heads.
RESULT_HEAD_BOUND = 100
RESULT = "result"


class DeliveryResourceReader(Protocol):
    def read(self, resource_id: ResourceId) -> bytes: ...


@dataclass(frozen=True)
class _Delivery:
    version_id: MessageId
    resource_id: ResourceId
    name: str
    delivered_at: float

    @property
    def id(self) -> str:
        return delivery_id(self.version_id)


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
            state = await self._child(caller, context_id, preparation=False)
            items: list[JsonObject] = []
            for delivery in self._deliveries(state):
                record = state.resources.get(delivery.resource_id)
                if record is None:
                    continue
                items.append(
                    {
                        "id": delivery.id,
                        "kind": RESULT,
                        "name": delivery.name,
                        "media_type": str(record.media_type),
                        "size": int(record.size),
                        "delivered_at": delivery.delivered_at,
                    }
                )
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
            state = await self._child(
                caller, request.context_id, preparation=preparation
            )
            chosen = next(
                (
                    item
                    for item in self._deliveries(state, history=True)
                    if item.id == request.delivery
                ),
                None,
            )
            record = None if chosen is None else state.resources.get(chosen.resource_id)
            if chosen is None or record is None:
                raise LookupError(
                    "This Agent has no such delivery; list them with deliveries()"
                )
            return DeliveredFile(
                name=chosen.name,
                media_type=str(record.media_type),
                size=int(record.size),
                content=None
                if preparation
                else self._resources(request.context_id).read(chosen.resource_id),
            )

    async def _child(
        self, caller: ContextCaller, context_id: ContextId, *, preparation: bool
    ) -> ContextState:
        read = self._access.preparation_target if preparation else self._access.target
        state = await read(caller, context_id, FileAccess.READ_ONLY)
        if state.record.parent_context_id != caller.context_id:
            raise ContextAccessDenied(
                "Only the Agent that opened a workspace reads what it delivered"
            )
        return state

    def _deliveries(
        self, state: ContextState, *, history: bool = False
    ) -> list[_Delivery]:
        results = work_results(state)
        versions = (
            results.versions() if history else results.current()[:RESULT_HEAD_BOUND]
        )
        return [
            _Delivery(
                item.ref.version_id,
                item.file.resource.resource_id,
                item.ref.name,
                float(item.occurred_at),
            )
            for item in versions
        ]
