"""Native Public events capability."""

from __future__ import annotations

from typing import Protocol

from perdura.sdk._generated.client_types import (
    IdempotencyKey,
)
from perdura.sdk._generated.models import (
    ContextEventListResponse,
    ContextId,
    EventActivityListResponse,
    EventCancellation,
    EventScheduleListResponse,
)
from perdura.sdk.errors import RemoteFailure
from returns.result import Result


class EventAPI(Protocol):
    async def list_events(
        self, context_id: ContextId
    ) -> Result[ContextEventListResponse, RemoteFailure]: ...
    async def list_event_activity(
        self,
        context_id: ContextId,
        *,
        event_id: str | None = None,
        since: float | None = None,
        until: float | None = None,
    ) -> Result[EventActivityListResponse, RemoteFailure]: ...
    async def list_event_schedule(
        self, context_id: ContextId, *, since: float, until: float
    ) -> Result[EventScheduleListResponse, RemoteFailure]: ...
    async def cancel_event(
        self, context_id: ContextId, event_id: str, *, idempotency_key: IdempotencyKey
    ) -> Result[EventCancellation, RemoteFailure]: ...
