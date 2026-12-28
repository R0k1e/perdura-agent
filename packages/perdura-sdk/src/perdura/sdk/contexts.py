"""Public Context creation, scheduling observations, guarded controls and metadata."""

from __future__ import annotations

from perdura.sdk._generated.client_types import ClientCallOptions, IdempotencyKey
from perdura.sdk._generated.models import (
    ContextCompletionView,
    ContextCreated,
    ContextCreateRequest,
    ContextId,
    ContextMetadataPatchRequest,
    ContextMetadataView,
    PublicContextControlRequest,
    PublicContextListView,
    PublicContextSchedulingView,
    PublicTaskPermissionsView,
    RevokeTaskPermissionRequest,
    TaskPermissionRevokeReceipt,
    WorkItemDelegated,
    WorkItemDelegateRequest,
    WorkItemResultView,
)
from perdura.sdk._generated.transport import GeneratedPublicTransport
from perdura.sdk._options import keyed_options, stamped_options
from perdura.sdk.errors import RemoteFailure
from returns.result import Result


class ContextAPI:
    def __init__(
        self, backend: GeneratedPublicTransport, call_options: ClientCallOptions | None
    ) -> None:
        self._backend = backend
        self._options = call_options

    async def list(self) -> Result[PublicContextListView, RemoteFailure]:
        """Every Context with its layer: Personal, a workspace or a worker."""
        return await self._backend.list_contexts(
            call_options=stamped_options(self._options)
        )

    async def create(
        self, request: ContextCreateRequest, *, idempotency_key: IdempotencyKey
    ) -> Result[ContextCreated, RemoteFailure]:
        return await self._backend.create_context(
            request, call_options=keyed_options(self._options, idempotency_key)
        )

    async def state(
        self, context_id: ContextId
    ) -> Result[PublicContextSchedulingView, RemoteFailure]:
        return await self._backend.get_context_state(
            context_id, call_options=stamped_options(self._options)
        )

    async def completion(
        self,
        context_id: ContextId,
        *,
        wait: bool = False,
        until_question: bool = False,
        message_id: str | None = None,
    ) -> Result[ContextCompletionView, RemoteFailure]:
        """Why the Context stopped; ``wait`` returns once it did.

        ``until_question`` also stops at an open request to the person.
        """
        return await self._backend.get_context_completion(
            context_id,
            wait=wait,
            until_question=until_question,
            message_id=message_id,
            call_options=stamped_options(self._options),
        )

    async def pause(
        self,
        context_id: ContextId,
        request: PublicContextControlRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicContextSchedulingView, RemoteFailure]:
        return await self._backend.pause_context(
            context_id,
            request,
            call_options=keyed_options(self._options, idempotency_key),
        )

    async def resume(
        self,
        context_id: ContextId,
        request: PublicContextControlRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicContextSchedulingView, RemoteFailure]:
        return await self._backend.resume_context(
            context_id,
            request,
            call_options=keyed_options(self._options, idempotency_key),
        )

    async def cancel(
        self,
        context_id: ContextId,
        request: PublicContextControlRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicContextSchedulingView, RemoteFailure]:
        return await self._backend.cancel_context(
            context_id,
            request,
            call_options=keyed_options(self._options, idempotency_key),
        )

    async def patch_metadata(
        self,
        context_id: ContextId,
        request: ContextMetadataPatchRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[ContextMetadataView, RemoteFailure]:
        return await self._backend.patch_context_metadata(
            context_id,
            request,
            call_options=keyed_options(self._options, idempotency_key),
        )

    async def delegate(
        self,
        context_id: ContextId,
        request: WorkItemDelegateRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[WorkItemDelegated, RemoteFailure]:
        """Hand one task to the Context; it receives it as a WorkItem it owns."""
        return await self._backend.delegate_work_item(
            context_id,
            request,
            call_options=keyed_options(self._options, idempotency_key),
        )

    async def work_item(
        self, context_id: ContextId, work_item_id: str, *, wait: bool = False
    ) -> Result[WorkItemResultView, RemoteFailure]:
        """Where the delegated WorkItem stands; ``wait`` returns once it ended."""
        return await self._backend.get_work_item(
            context_id,
            work_item_id,
            wait=wait,
            call_options=stamped_options(self._options),
        )

    async def list_task_permissions(
        self,
    ) -> Result[PublicTaskPermissionsView, RemoteFailure]:
        """Per-task sandbox permissions held by every open Context."""
        return await self._backend.list_task_permissions(
            call_options=stamped_options(self._options)
        )

    async def revoke_task_permission(
        self,
        context_id: ContextId,
        request: RevokeTaskPermissionRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[TaskPermissionRevokeReceipt, RemoteFailure]:
        """Take back one exact per-task sandbox permission from a Context."""
        return await self._backend.revoke_task_permission(
            context_id,
            request,
            call_options=keyed_options(self._options, idempotency_key),
        )
