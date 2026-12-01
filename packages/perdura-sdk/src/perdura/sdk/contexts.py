"""Public Context goal observations, guarded controls, metadata and retention."""

from __future__ import annotations

from typing import Protocol

from perdura.sdk._generated.client_types import IdempotencyKey
from perdura.sdk._generated.models import (
    ContextCompletionReport,
    ContextCreated,
    ContextCreateRequest,
    ContextGoalResult,
    ContextId,
    ContextMetadataPatchRequest,
    ContextMetadataView,
    PublicContextControlRequest,
    PublicContextListView,
    PublicContextSchedulingView,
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

    async def completion(
        self, context_id: ContextId, *, wait_for_result: bool = False
    ) -> Result[ContextCompletionReport, RemoteFailure]: ...

    async def result(
        self, context_id: ContextId, *, wait_for_result: bool = False
    ) -> Result[ContextGoalResult, RemoteFailure]:
        """Observe the goal, optionally waiting within the Host operation deadline.

        A timeout leaves the goal pending; another observation can wait again.
        """
        ...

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
