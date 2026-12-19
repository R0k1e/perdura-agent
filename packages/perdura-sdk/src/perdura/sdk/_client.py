"""Public client capabilities over the sole generated native transport."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
from perdura.sdk._generated.client_types import (
    ChannelId,
    ClientCallOptions,
    FileContent,
    FileUploadRequest,
    IdempotencyKey,
    MessageLogCursor,
    RequestId,
)
from perdura.sdk._generated.models import (
    AuthorizationBlockReview,
    AuthorizationReviewReceipt,
    BackendDirectoryLevel,
    Channel,
    ChannelEvent,
    ChannelListResponse,
    ChannelMessagePage,
    ChannelReplyThreadPage,
    ChannelSeen,
    ContextCreated,
    ContextCreateRequest,
    ContextEventListResponse,
    ContextId,
    ContextMetadataPatchRequest,
    ContextMetadataView,
    EventActivityListResponse,
    EventCancellation,
    EventScheduleListResponse,
    FilesystemRoot,
    FilesystemRootsView,
    FilesystemTreeView,
    InteractionReply,
    InteractionResult,
    MarkChannelSeenRequest,
    MessageReceipt,
    MessageRequest,
    PublicContextControlRequest,
    PublicContextListView,
    PublicContextSchedulingView,
    PublicDamagedWorkspaceDeleteRequest,
    PublicDamagedWorkspaceDeletionView,
    PublicWorkspaceArchiveRequest,
    PublicWorkspaceDeleteRequest,
    PublicWorkspaceDeletionView,
    PublicWorkspaceLifecycleView,
    PublicWorkspaceListView,
    PublicWorkspaceRestoreRequest,
    RenameChannelRequest,
    ResourceUploadResponse,
    WorkItemDelegated,
    WorkItemDelegateRequest,
    WorkItemResultView,
)
from perdura.sdk._generated.transport import GeneratedPublicTransport
from perdura.sdk.channels import ChannelAPI
from perdura.sdk.contexts import ContextAPI
from perdura.sdk.errors import RemoteFailure
from perdura.sdk.events import EventAPI
from perdura.sdk.files import FileAPI
from perdura.sdk.interactions import InteractionAPI
from perdura.sdk.workspaces import WorkspaceAPI
from returns.result import Result


def _call_options(configured: ClientCallOptions | None) -> ClientCallOptions:
    return (
        configured
        if configured is not None
        else ClientCallOptions(request_id=RequestId(str(uuid4())))
    )


def _mutation_options(
    configured: ClientCallOptions | None, key: IdempotencyKey
) -> ClientCallOptions:
    return _call_options(configured).model_copy(update={"idempotency_key": key})


class _ReplaceClosedIdleTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self._inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await self._inner.handle_async_request(request)
        except (httpx.NetworkError, httpx.RemoteProtocolError) as error:
            if isinstance(error, httpx.ConnectError):
                raise
            return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


class _ContextCapability:
    def __init__(
        self, backend: GeneratedPublicTransport, call_options: ClientCallOptions | None
    ) -> None:
        self._backend = backend
        self._options = call_options

    async def list(self) -> Result[PublicContextListView, RemoteFailure]:
        return await self._backend.list_contexts(
            call_options=_call_options(self._options)
        )

    async def create(
        self, request: ContextCreateRequest, *, idempotency_key: IdempotencyKey
    ) -> Result[ContextCreated, RemoteFailure]:
        return await self._backend.create_context(
            request, call_options=_mutation_options(self._options, idempotency_key)
        )

    async def state(
        self, context_id: ContextId
    ) -> Result[PublicContextSchedulingView, RemoteFailure]:
        return await self._backend.get_context_state(
            context_id, call_options=_call_options(self._options)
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
            call_options=_mutation_options(self._options, idempotency_key),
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
            call_options=_mutation_options(self._options, idempotency_key),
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
            call_options=_mutation_options(self._options, idempotency_key),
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
            call_options=_mutation_options(self._options, idempotency_key),
        )

    async def delegate(
        self,
        context_id: ContextId,
        request: WorkItemDelegateRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[WorkItemDelegated, RemoteFailure]:
        return await self._backend.delegate_work_item(
            context_id,
            request,
            call_options=_mutation_options(self._options, idempotency_key),
        )

    async def work_item(
        self, context_id: ContextId, work_item_id: str, *, wait: bool = False
    ) -> Result[WorkItemResultView, RemoteFailure]:
        return await self._backend.get_work_item(
            context_id,
            work_item_id,
            wait=wait,
            call_options=_call_options(self._options),
        )


class _WorkspaceCapability:
    def __init__(
        self, backend: GeneratedPublicTransport, call_options: ClientCallOptions | None
    ) -> None:
        self._backend = backend
        self._options = call_options

    async def list(self) -> Result[PublicWorkspaceListView, RemoteFailure]:
        return await self._backend.list_workspaces(
            call_options=_call_options(self._options)
        )

    async def lifecycle(
        self, workspace_id: ContextId, *, wait_for_archived: bool = False
    ) -> Result[PublicWorkspaceLifecycleView, RemoteFailure]:
        return await self._backend.get_workspace_lifecycle(
            workspace_id,
            wait_for_archived=wait_for_archived,
            call_options=_call_options(self._options),
        )

    async def archive(
        self,
        workspace_id: ContextId,
        request: PublicWorkspaceArchiveRequest,
        *,
        wait_for_archived: bool = False,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicWorkspaceLifecycleView, RemoteFailure]:
        return await self._backend.archive_workspace(
            workspace_id,
            request,
            wait_for_archived=wait_for_archived,
            call_options=_mutation_options(self._options, idempotency_key),
        )

    async def restore(
        self,
        workspace_id: ContextId,
        request: PublicWorkspaceRestoreRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicWorkspaceLifecycleView, RemoteFailure]:
        return await self._backend.restore_workspace(
            workspace_id,
            request,
            call_options=_mutation_options(self._options, idempotency_key),
        )

    async def delete(
        self,
        workspace_id: ContextId,
        request: PublicWorkspaceDeleteRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicWorkspaceDeletionView, RemoteFailure]:
        return await self._backend.delete_workspace(
            workspace_id,
            request,
            call_options=_mutation_options(self._options, idempotency_key),
        )

    async def delete_damaged(
        self,
        workspace_id: ContextId,
        request: PublicDamagedWorkspaceDeleteRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[PublicDamagedWorkspaceDeletionView, RemoteFailure]:
        return await self._backend.delete_damaged_workspace(
            workspace_id,
            request,
            call_options=_mutation_options(self._options, idempotency_key),
        )


class _ChannelCapability:
    def __init__(
        self, backend: GeneratedPublicTransport, call_options: ClientCallOptions | None
    ) -> None:
        self._backend = backend
        self._options = call_options

    async def list_channels(
        self, context_id: ContextId
    ) -> Result[ChannelListResponse, RemoteFailure]:
        return await self._backend.list_channels(
            context_id, call_options=_call_options(self._options)
        )

    async def send_message(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: MessageRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[MessageReceipt, RemoteFailure]:
        return await self._backend.send_message(
            context_id,
            channel_id,
            request,
            call_options=_mutation_options(self._options, idempotency_key),
        )

    async def list_messages(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        limit: int = 200,
        cursor: str | None = None,
        sender: str | None = None,
        kind: str | None = None,
    ) -> Result[ChannelMessagePage, RemoteFailure]:
        return await self._backend.list_messages(
            context_id,
            channel_id,
            limit,
            cursor,
            sender,
            kind,
            call_options=_call_options(self._options),
        )

    async def get_reply_thread(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        anchor: str,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Result[ChannelReplyThreadPage, RemoteFailure]:
        return await self._backend.reply_thread(
            context_id,
            channel_id,
            anchor,
            limit,
            cursor,
            call_options=_call_options(self._options),
        )

    async def rename_channel(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: RenameChannelRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[Channel, RemoteFailure]:
        return await self._backend.rename_channel(
            context_id,
            channel_id,
            request,
            call_options=_mutation_options(self._options, idempotency_key),
        )

    async def mark_channel_seen(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: MarkChannelSeenRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[ChannelSeen, RemoteFailure]:
        return await self._backend.mark_seen(
            context_id,
            channel_id,
            request,
            call_options=_mutation_options(self._options, idempotency_key),
        )

    async def open_stream(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        after_cursor: MessageLogCursor | None = None,
    ) -> Result[AsyncIterator[ChannelEvent], RemoteFailure]:
        return await self._backend.open_channel_stream(
            context_id,
            channel_id,
            after_cursor=after_cursor,
            call_options=_call_options(self._options),
        )


class _InteractionCapability:
    def __init__(
        self, backend: GeneratedPublicTransport, call_options: ClientCallOptions | None
    ) -> None:
        self._backend = backend
        self._options = call_options

    async def respond(
        self,
        context_id: ContextId,
        reply: InteractionReply,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[InteractionResult, RemoteFailure]:
        return await self._backend.respond_to_interaction(
            context_id,
            reply,
            call_options=_mutation_options(self._options, idempotency_key),
        )

    async def review_block(
        self,
        context_id: ContextId,
        review: AuthorizationBlockReview,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[AuthorizationReviewReceipt, RemoteFailure]:
        return await self._backend.review_authorization_block(
            context_id,
            review,
            call_options=_mutation_options(self._options, idempotency_key),
        )


class _EventCapability:
    def __init__(
        self, backend: GeneratedPublicTransport, call_options: ClientCallOptions | None
    ) -> None:
        self._backend = backend
        self._options = call_options

    async def list_events(
        self, context_id: ContextId
    ) -> Result[ContextEventListResponse, RemoteFailure]:
        return await self._backend.list_events(
            context_id, call_options=_call_options(self._options)
        )

    async def list_event_activity(
        self,
        context_id: ContextId,
        *,
        event_id: str | None = None,
        since: float | None = None,
        until: float | None = None,
    ) -> Result[EventActivityListResponse, RemoteFailure]:
        return await self._backend.event_activity(
            context_id,
            event_id,
            since,
            until,
            call_options=_call_options(self._options),
        )

    async def list_event_schedule(
        self, context_id: ContextId, *, since: float, until: float
    ) -> Result[EventScheduleListResponse, RemoteFailure]:
        return await self._backend.event_schedule(
            context_id, since, until, call_options=_call_options(self._options)
        )

    async def cancel_event(
        self, context_id: ContextId, event_id: str, *, idempotency_key: IdempotencyKey
    ) -> Result[EventCancellation, RemoteFailure]:
        return await self._backend.cancel_event(
            context_id,
            event_id,
            call_options=_mutation_options(self._options, idempotency_key),
        )


class _FileCapability:
    def __init__(
        self, backend: GeneratedPublicTransport, call_options: ClientCallOptions | None
    ) -> None:
        self._backend = backend
        self._options = call_options

    async def list_backend_directories(
        self, path: str | None = None
    ) -> Result[BackendDirectoryLevel, RemoteFailure]:
        return await self._backend.list_backend_directories(
            path, call_options=_call_options(self._options)
        )

    async def upload(
        self, request: FileUploadRequest, *, idempotency_key: IdempotencyKey
    ) -> Result[ResourceUploadResponse, RemoteFailure]:
        return await self._backend.upload(
            request,
            context_id=None,
            call_options=_mutation_options(self._options, idempotency_key),
        )

    async def upload_context(
        self,
        context_id: ContextId,
        request: FileUploadRequest,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[ResourceUploadResponse, RemoteFailure]:
        return await self._backend.upload(
            request,
            context_id=context_id,
            call_options=_mutation_options(self._options, idempotency_key),
        )

    async def roots(
        self, context_id: ContextId
    ) -> Result[FilesystemRootsView, RemoteFailure]:
        return await self._backend.roots(
            context_id, call_options=_call_options(self._options)
        )

    async def list_files(
        self,
        context_id: ContextId,
        root: FilesystemRoot = FilesystemRoot.WORKSPACE,
        path: str = "",
    ) -> Result[FilesystemTreeView, RemoteFailure]:
        return await self._backend.tree(
            context_id,
            root,
            path,
            call_options=_call_options(self._options),
        )

    async def read_file(
        self,
        context_id: ContextId,
        root: FilesystemRoot,
        path: str,
    ) -> Result[FileContent, RemoteFailure]:
        return await self._backend.content(
            context_id,
            root,
            path,
            call_options=_call_options(self._options),
        )

    async def read_resource(
        self, context_id: ContextId, resource_id: str
    ) -> Result[FileContent, RemoteFailure]:
        return await self._backend.read_resource(
            context_id, resource_id, call_options=_call_options(self._options)
        )


class Client:
    """Remote Python client for native Public HTTP capabilities."""

    _backend: GeneratedPublicTransport
    _options: ClientCallOptions | None
    channels: ChannelAPI
    contexts: ContextAPI
    events: EventAPI
    interactions: InteractionAPI
    files: FileAPI
    workspaces: WorkspaceAPI

    def __init__(self) -> None:
        raise TypeError(
            "[Client.__init__] direct construction is forbidden; "
            "use Client.connect(...)"
        )

    @classmethod
    def _from_backend(
        cls,
        backend: GeneratedPublicTransport,
        call_options: ClientCallOptions | None = None,
    ) -> Client:
        client = cls.__new__(cls)
        client._backend = backend
        client._options = call_options
        client.channels = _ChannelCapability(backend, call_options)
        client.contexts = _ContextCapability(backend, call_options)
        client.events = _EventCapability(backend, call_options)
        client.interactions = _InteractionCapability(backend, call_options)
        client.files = _FileCapability(backend, call_options)
        client.workspaces = _WorkspaceCapability(backend, call_options)
        return client

    @classmethod
    @asynccontextmanager
    async def connect(
        cls,
        base_url: str,
        *,
        token: str | None = None,
        timeout: httpx.Timeout | float = 3600.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> AsyncIterator[Client]:
        """Send an explicit Instance token on every request, including streams.

        Omission sends no credential and lets the Host return its typed
        authentication refusal. The SDK never reads local credential material.
        """
        backend = GeneratedPublicTransport(
            base_url,
            token=token,
            timeout=timeout,
            transport=_ReplaceClosedIdleTransport() if transport is None else transport,
        )
        client = cls._from_backend(backend)
        try:
            yield client
        finally:
            await backend.aclose()

    def with_call_options(self, call_options: ClientCallOptions) -> Client:
        return Client._from_backend(self._backend, call_options)

    async def rotate_api_token(
        self, *, idempotency_key: IdempotencyKey
    ) -> Result[None, RemoteFailure]:
        """Rotate on the running Host; acquire its replacement file out of band."""
        return await self._backend.rotate_api_token(
            call_options=_mutation_options(self._options, idempotency_key)
        )
