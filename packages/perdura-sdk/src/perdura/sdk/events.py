"""Native Public events capability."""

from __future__ import annotations

from perdura.sdk._generated.client_types import (
    ClientCallOptions,
    IdempotencyKey,
)
from perdura.sdk._generated.models import (
    ContextEventListResponse,
    ContextId,
    EventActivityListResponse,
    EventCancellation,
    EventScheduleListResponse,
    UnreadableContextEventListResponse,
)
from perdura.sdk._generated.transport import GeneratedPublicTransport
from perdura.sdk._options import keyed_options, stamped_options
from perdura.sdk.errors import RemoteFailure
from returns.result import Result


class EventAPI:
    def __init__(
        self, backend: GeneratedPublicTransport, call_options: ClientCallOptions | None
    ) -> None:
        self._backend = backend
        self._options = call_options

    async def list_events(
        self, context_id: ContextId
    ) -> Result[ContextEventListResponse, RemoteFailure]:
        return await self._backend.list_events(
            context_id, call_options=stamped_options(self._options)
        )

    async def list_unreadable_events(
        self, context_id: ContextId
    ) -> Result[UnreadableContextEventListResponse, RemoteFailure]:
        """The subscriptions `list_events` leaves out: their stored row is damaged."""

        return await self._backend.unreadable_events(
            context_id, call_options=stamped_options(self._options)
        )

    async def list_event_activity(
        self,
        context_id: ContextId,
        *,
        event_id: str | None = None,
        since: float | None = None,
        until: float | None = None,
        limit: int | None = None,
        before: str | None = None,
    ) -> Result[EventActivityListResponse, RemoteFailure]:
        """What occurred, newest first; all of it unless `limit` says how much.

        A page is in the order of recording, and `before`, the `activity_id` of
        its last entry, reads the next one.
        """

        return await self._backend.event_activity(
            context_id,
            event_id,
            since,
            until,
            limit,
            before,
            call_options=stamped_options(self._options),
        )

    async def list_event_schedule(
        self, context_id: ContextId, *, since: float, until: float
    ) -> Result[EventScheduleListResponse, RemoteFailure]:
        return await self._backend.event_schedule(
            context_id, since, until, call_options=stamped_options(self._options)
        )

    async def cancel_event(
        self, context_id: ContextId, event_id: str, *, idempotency_key: IdempotencyKey
    ) -> Result[EventCancellation, RemoteFailure]:
        return await self._backend.cancel_event(
            context_id,
            event_id,
            call_options=keyed_options(self._options, idempotency_key),
        )
