"""Public Context creation, scheduling observations, guarded controls and metadata."""

from __future__ import annotations

from typing import Protocol

from perdura.sdk._generated.client_types import IdempotencyKey
from perdura.sdk._generated.models import (
    ContextCreated,
    ContextCreateRequest,
    ContextId,
    ContextMetadataPatchRequest,
    ContextMetadataView,
    PublicContextControlRequest,
    PublicContextListView,
    PublicContextSchedulingView,
    WorkItemDelegated,
    WorkItemDelegateRequest,
    WorkItemResultView,
)
from perdura.sdk.errors import RemoteFailure
from returns.result import Result


class ContextAPI(Protocol):
    async def list(self) -> Result[PublicContextListView, RemoteFailure]:
        """Every Context with its layer: Personal, a workspace or a worker."""
        ...

    async def create(
        self, request: ContextCreateRequest, *, idempotency_key: IdempotencyKey
    ) -> Result[ContextCreated, RemoteFailure]: ...

    async def state(
        self, context_id: ContextId
    ) -> Result[PublicContextSchedulingView, RemoteFailure]: ...
    async def pause(
        self,
        context_id: ContextId,
        request: PublicContextControlRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicContextSchedulingView, RemoteFailure]: ...
    async def resume(
        self,
        context_id: ContextId,
        request: PublicContextControlRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicContextSchedulingView, RemoteFailure]: ...
    async def cancel(
        self,
        context_id: ContextId,
        request: PublicContextControlRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicContextSchedulingView, RemoteFailure]: ...
    async def patch_metadata(
        self,
        context_id: ContextId,
        request: ContextMetadataPatchRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[ContextMetadataView, RemoteFailure]: ...
    async def delegate(
        self,
        context_id: ContextId,
        request: WorkItemDelegateRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[WorkItemDelegated, RemoteFailure]:
        """Hand one task to the Context; it receives it as a WorkItem it owns."""
        ...

    async def work_item(
        self, context_id: ContextId, work_item_id: str, *, wait: bool = False
    ) -> Result[WorkItemResultView, RemoteFailure]:
        """Where the delegated WorkItem stands; ``wait`` returns once it ended."""
        ...
