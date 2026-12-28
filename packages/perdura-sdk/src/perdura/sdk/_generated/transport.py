"""Generated Public HTTP transport. Do not edit by hand."""

# Generated from schemas/openapi/public-v1.json.
# Public OpenAPI SHA256: 65ff09ead7a083218ac001e6b6ec2fbc203146a8effd574c92ae21b622dd7345
from __future__ import annotations

import re
from collections.abc import AsyncIterator, Callable, Mapping
from typing import TypeVar
from urllib.parse import quote

import httpx
from httpx_sse import EventSource
from perdura.sdk._generated import operation_inventory as operations
from perdura.sdk._generated.client_types import (
    ChannelId,
    ClientCallOptions,
    FileContent,
    FileUploadRequest,
    MessageLogCursor,
)
from perdura.sdk._generated.models import (
    AuthorizationBlockReview,
    AuthorizationReviewReceipt,
    BackendDirectoryLevel,
    Channel,
    ChannelEvent,
    ChannelEventKind,
    ChannelListResponse,
    ChannelMessagePage,
    ChannelMessageView,
    ChannelReplyThreadPage,
    ChannelSeen,
    ContextCompletionView,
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
    PublicTaskPermissionsView,
    PublicWorkspaceArchiveRequest,
    PublicWorkspaceDeleteRequest,
    PublicWorkspaceDeletionView,
    PublicWorkspaceLifecycleView,
    PublicWorkspaceListView,
    PublicWorkspaceRestoreRequest,
    RenameChannelRequest,
    ResourceUploadResponse,
    RevokeTaskPermissionRequest,
    TaskPermissionRevokeReceipt,
    UnreadableContextEventListResponse,
    UnreadableRecord,
    WorkItemDelegated,
    WorkItemDelegateRequest,
    WorkItemResultView,
)
from perdura.sdk.errors import (
    ClientClosedTransportFailure,
    InvalidOptionsTransportFailure,
    ProtocolTransportFailure,
    RemoteFailure,
    RemoteProblem,
    RemoteProblemEnvelope,
    TimeoutTransportFailure,
    UnavailableTransportFailure,
)
from pydantic import TypeAdapter, ValidationError
from returns.result import Failure, Result, Success

_ResponseT = TypeVar("_ResponseT")
_PATH_PARAMETER_PATTERN = re.compile(r"{([a-z_][a-z0-9_]*)}")


def _query(**values: str | int | float | None) -> dict[str, str | int | float]:
    return {key: value for key, value in values.items() if value is not None}


def _context_path(context_id: ContextId) -> dict[str, str]:
    return {"context_id": context_id.root}


def _workspace_path(workspace_id: ContextId) -> dict[str, str]:
    return {"workspace_id": workspace_id.root}


def _operation_path(
    operation: operations.PublicOperation,
    path_parameters: Mapping[str, str],
) -> str:
    expected_parameters = frozenset(_PATH_PARAMETER_PATTERN.findall(operation.path))
    received_parameters = frozenset(path_parameters)
    if received_parameters != expected_parameters:
        raise ValueError(
            "transport.py:_operation_path: operation path parameters do not match; "
            f"operation_id={operation.operation_id!r}; "
            f"expected={tuple(sorted(expected_parameters))!r}; "
            f"received={tuple(sorted(received_parameters))!r}"
        )
    encoded_parameters = {
        parameter_name: quote(parameter_value, safe="")
        for parameter_name, parameter_value in path_parameters.items()
    }
    return operation.path.format_map(encoded_parameters)


def _decode_channel_event(event: str, data: str, event_id: str) -> ChannelEvent:
    kind = ChannelEventKind(event)
    return ChannelEvent(
        kind=kind,
        data=None
        if kind in {ChannelEventKind.KEEPALIVE, ChannelEventKind.UNREADABLE}
        else ChannelMessageView.model_validate_json(data),
        unreadable=UnreadableRecord.model_validate_json(data)
        if kind is ChannelEventKind.UNREADABLE
        else None,
        cursor=MessageLogCursor(event_id) if event_id else None,
    )


def _remote_problem(
    response: httpx.Response,
    *,
    request_id: str,
) -> RemoteProblem | ProtocolTransportFailure:
    try:
        return RemoteProblemEnvelope.model_validate_json(response.content).detail
    except ValidationError:
        return ProtocolTransportFailure(
            request_id=request_id, status_code=response.status_code
        )


class GeneratedPublicTransport:
    def __init__(
        self,
        base_url: str,
        *,
        token: str | None,
        timeout: httpx.Timeout | float,
        transport: httpx.AsyncBaseTransport | None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout,
            transport=transport,
            headers={"Authorization": f"Bearer {token}"} if token is not None else {},
        )
        self._closed = False

    async def rotate_api_token(
        self, *, call_options: ClientCallOptions
    ) -> Result[None, RemoteFailure]:
        return await self._request(
            operations.AUTHENTICATION_ROTATE,
            path_parameters={},
            decode=lambda _content: None,
            call_options=call_options,
        )

    async def _request(
        self,
        operation: operations.PublicOperation,
        *,
        path_parameters: Mapping[str, str],
        decode: Callable[[bytes], _ResponseT],
        call_options: ClientCallOptions,
        body: dict[str, object] | None = None,
        params: dict[str, str | int | float] | None = None,
    ) -> Result[_ResponseT, RemoteFailure]:
        request_id = str(call_options.request_id)
        request_headers = {"X-Request-ID": request_id}
        if call_options.idempotency_key is not None:
            request_headers["Idempotency-Key"] = str(call_options.idempotency_key)
        if self._closed:
            return Failure(ClientClosedTransportFailure(request_id=request_id))
        request_path = _operation_path(operation, path_parameters)
        try:
            response = await self._client.request(
                operation.method,
                request_path,
                json=body,
                params=params,
                headers=request_headers,
            )
        except httpx.TimeoutException:
            return Failure(TimeoutTransportFailure(request_id=request_id))
        except httpx.TransportError:
            return Failure(UnavailableTransportFailure(request_id=request_id))
        if response.is_error:
            return Failure(_remote_problem(response, request_id=request_id))
        try:
            result = decode(response.content)
        except ValidationError:
            return Failure(
                ProtocolTransportFailure(
                    request_id=request_id,
                    status_code=response.status_code,
                )
            )
        return Success(result)

    async def _upload_file[UploadResponseT](
        self,
        operation: operations.PublicOperation,
        request: FileUploadRequest,
        *,
        path_parameters: Mapping[str, str],
        decode: Callable[[bytes], UploadResponseT],
        call_options: ClientCallOptions,
        reply_to_message_id: str | None = None,
    ) -> Result[UploadResponseT, RemoteFailure]:
        request_id = str(call_options.request_id)
        if self._closed:
            return Failure(ClientClosedTransportFailure(request_id=request_id))
        idempotency_key = call_options.idempotency_key
        if idempotency_key is None:
            return Failure(
                InvalidOptionsTransportFailure(
                    message="A stable Idempotency-Key is required for file upload.",
                    request_id=request_id,
                )
            )
        request_path = _operation_path(operation, path_parameters)
        try:
            response = await self._client.request(
                operation.method,
                request_path,
                files={
                    "file": (
                        request.filename,
                        request.content,
                        request.media_type,
                    )
                },
                data=(
                    {"reply_to_message_id": reply_to_message_id}
                    if reply_to_message_id is not None
                    else None
                ),
                headers={
                    "X-Request-ID": request_id,
                    "Idempotency-Key": str(idempotency_key),
                },
            )
        except httpx.TimeoutException:
            return Failure(TimeoutTransportFailure(request_id=request_id))
        except httpx.TransportError:
            return Failure(UnavailableTransportFailure(request_id=request_id))
        if response.is_error:
            return Failure(_remote_problem(response, request_id=request_id))
        try:
            value = decode(response.content)
        except ValidationError:
            return Failure(
                ProtocolTransportFailure(
                    request_id=request_id,
                    status_code=response.status_code,
                )
            )
        return Success(value)

    async def _read_file(
        self,
        operation: operations.PublicOperation,
        *,
        path_parameters: Mapping[str, str],
        params: Mapping[str, str | int | float] | None,
        call_options: ClientCallOptions,
    ) -> Result[FileContent, RemoteFailure]:
        request_id = str(call_options.request_id)
        if self._closed:
            return Failure(ClientClosedTransportFailure(request_id=request_id))
        request_path = _operation_path(operation, path_parameters)
        try:
            response = await self._client.request(
                operation.method,
                request_path,
                params=params,
                headers={"X-Request-ID": request_id},
            )
        except httpx.TimeoutException:
            return Failure(TimeoutTransportFailure(request_id=request_id))
        except httpx.TransportError:
            return Failure(UnavailableTransportFailure(request_id=request_id))
        if response.is_error:
            return Failure(_remote_problem(response, request_id=request_id))
        media_type = response.headers.get("content-type", "application/octet-stream")
        return Success(FileContent(content=response.content, media_type=media_type))

    async def _open_stream(
        self,
        operation: operations.PublicOperation,
        *,
        path_parameters: Mapping[str, str],
        params: Mapping[str, str | int | float] | None,
        decode: Callable[[str, str, str], _ResponseT],
        call_options: ClientCallOptions,
    ) -> Result[AsyncIterator[_ResponseT], RemoteFailure]:
        request_id = str(call_options.request_id)
        if self._closed:
            return Failure(ClientClosedTransportFailure(request_id=request_id))
        request_path = _operation_path(operation, path_parameters)
        request = self._client.build_request(
            operation.method,
            request_path,
            params=params,
            headers={"X-Request-ID": request_id},
        )
        try:
            response = await self._client.send(request, stream=True)
        except httpx.TimeoutException:
            return Failure(TimeoutTransportFailure(request_id=request_id))
        except httpx.TransportError:
            return Failure(UnavailableTransportFailure(request_id=request_id))
        if response.is_error:
            await response.aread()
            await response.aclose()
            return Failure(_remote_problem(response, request_id=request_id))

        async def body() -> AsyncIterator[_ResponseT]:
            try:
                async for server_event in EventSource(response).aiter_sse():
                    # A frame without data is no event: httpx-sse reports the
                    # blank line after a keepalive comment once an id was seen.
                    if not server_event.data:
                        continue
                    yield decode(
                        server_event.event,
                        server_event.data,
                        server_event.id,
                    )
            finally:
                await response.aclose()

        return Success(body())

    async def create_context(
        self, request: ContextCreateRequest, *, call_options: ClientCallOptions
    ) -> Result[ContextCreated, RemoteFailure]:
        return await self._request(
            operations.CONTEXTS_CREATE,
            body=request.model_dump(mode="json"),
            path_parameters={},
            decode=TypeAdapter(ContextCreated).validate_json,
            call_options=call_options,
        )

    async def list_contexts(
        self, *, call_options: ClientCallOptions
    ) -> Result[PublicContextListView, RemoteFailure]:
        return await self._request(
            operations.CONTEXTS_LIST,
            path_parameters={},
            decode=TypeAdapter(PublicContextListView).validate_json,
            call_options=call_options,
        )

    async def get_context_state(
        self, context_id: ContextId, *, call_options: ClientCallOptions
    ) -> Result[PublicContextSchedulingView, RemoteFailure]:
        return await self._request(
            operations.CONTEXTS_STATE,
            path_parameters=_context_path(context_id),
            decode=TypeAdapter(PublicContextSchedulingView).validate_json,
            call_options=call_options,
        )

    async def pause_context(
        self,
        context_id: ContextId,
        request: PublicContextControlRequest,
        *,
        call_options: ClientCallOptions,
    ) -> Result[PublicContextSchedulingView, RemoteFailure]:
        return await self._request(
            operations.CONTEXTS_PAUSE,
            path_parameters=_context_path(context_id),
            decode=TypeAdapter(PublicContextSchedulingView).validate_json,
            call_options=call_options,
            body=request.model_dump(mode="json"),
        )

    async def get_context_completion(
        self,
        context_id: ContextId,
        *,
        wait: bool = False,
        until_question: bool = False,
        message_id: str | None = None,
        call_options: ClientCallOptions,
    ) -> Result[ContextCompletionView, RemoteFailure]:
        return await self._request(
            operations.CONTEXTS_COMPLETION,
            path_parameters=_context_path(context_id),
            decode=TypeAdapter(ContextCompletionView).validate_json,
            call_options=call_options,
            params=_query(
                wait=str(wait).lower(),
                until_question=str(until_question).lower(),
                message_id=message_id,
            ),
        )

    async def delegate_work_item(
        self,
        context_id: ContextId,
        request: WorkItemDelegateRequest,
        *,
        call_options: ClientCallOptions,
    ) -> Result[WorkItemDelegated, RemoteFailure]:
        return await self._request(
            operations.WORK_ITEMS_DELEGATE,
            path_parameters=_context_path(context_id),
            decode=TypeAdapter(WorkItemDelegated).validate_json,
            call_options=call_options,
            body=request.model_dump(mode="json", exclude_none=True),
        )

    async def get_work_item(
        self,
        context_id: ContextId,
        work_item_id: str,
        *,
        wait: bool = False,
        call_options: ClientCallOptions,
    ) -> Result[WorkItemResultView, RemoteFailure]:
        return await self._request(
            operations.WORK_ITEMS_GET,
            path_parameters={
                **_context_path(context_id),
                "work_item_id": quote(work_item_id, safe=""),
            },
            decode=TypeAdapter(WorkItemResultView).validate_json,
            call_options=call_options,
            params={"wait": str(wait).lower()},
        )

    async def resume_context(
        self,
        context_id: ContextId,
        request: PublicContextControlRequest,
        *,
        call_options: ClientCallOptions,
    ) -> Result[PublicContextSchedulingView, RemoteFailure]:
        return await self._request(
            operations.CONTEXTS_RESUME,
            path_parameters=_context_path(context_id),
            decode=TypeAdapter(PublicContextSchedulingView).validate_json,
            call_options=call_options,
            body=request.model_dump(mode="json"),
        )

    async def cancel_context(
        self,
        context_id: ContextId,
        request: PublicContextControlRequest,
        *,
        call_options: ClientCallOptions,
    ) -> Result[PublicContextSchedulingView, RemoteFailure]:
        return await self._request(
            operations.CONTEXTS_CANCEL,
            path_parameters=_context_path(context_id),
            decode=TypeAdapter(PublicContextSchedulingView).validate_json,
            call_options=call_options,
            body=request.model_dump(mode="json"),
        )

    async def list_workspaces(
        self, *, call_options: ClientCallOptions
    ) -> Result[PublicWorkspaceListView, RemoteFailure]:
        return await self._request(
            operations.WORKSPACES_LIST,
            path_parameters={},
            decode=TypeAdapter(PublicWorkspaceListView).validate_json,
            call_options=call_options,
        )

    async def get_workspace_lifecycle(
        self,
        workspace_id: ContextId,
        *,
        wait_for_archived: bool = False,
        call_options: ClientCallOptions,
    ) -> Result[PublicWorkspaceLifecycleView, RemoteFailure]:
        return await self._request(
            operations.WORKSPACES_LIFECYCLE,
            path_parameters=_workspace_path(workspace_id),
            decode=TypeAdapter(PublicWorkspaceLifecycleView).validate_json,
            call_options=call_options,
            params={"wait_for_archived": str(wait_for_archived).lower()},
        )

    async def archive_workspace(
        self,
        workspace_id: ContextId,
        request: PublicWorkspaceArchiveRequest,
        *,
        wait_for_archived: bool = False,
        call_options: ClientCallOptions,
    ) -> Result[PublicWorkspaceLifecycleView, RemoteFailure]:
        return await self._request(
            operations.WORKSPACES_ARCHIVE,
            path_parameters=_workspace_path(workspace_id),
            decode=TypeAdapter(PublicWorkspaceLifecycleView).validate_json,
            call_options=call_options,
            body=request.model_dump(mode="json"),
            params={"wait_for_archived": str(wait_for_archived).lower()},
        )

    async def restore_workspace(
        self,
        workspace_id: ContextId,
        request: PublicWorkspaceRestoreRequest,
        *,
        call_options: ClientCallOptions,
    ) -> Result[PublicWorkspaceLifecycleView, RemoteFailure]:
        return await self._request(
            operations.WORKSPACES_RESTORE,
            path_parameters=_workspace_path(workspace_id),
            decode=TypeAdapter(PublicWorkspaceLifecycleView).validate_json,
            call_options=call_options,
            body=request.model_dump(mode="json"),
        )

    async def delete_workspace(
        self,
        workspace_id: ContextId,
        request: PublicWorkspaceDeleteRequest,
        *,
        call_options: ClientCallOptions,
    ) -> Result[PublicWorkspaceDeletionView, RemoteFailure]:
        return await self._request(
            operations.WORKSPACES_DELETE,
            path_parameters=_workspace_path(workspace_id),
            decode=TypeAdapter(PublicWorkspaceDeletionView).validate_json,
            call_options=call_options,
            body=request.model_dump(mode="json"),
        )

    async def delete_damaged_workspace(
        self,
        workspace_id: ContextId,
        request: PublicDamagedWorkspaceDeleteRequest,
        *,
        call_options: ClientCallOptions,
    ) -> Result[PublicDamagedWorkspaceDeletionView, RemoteFailure]:
        return await self._request(
            operations.WORKSPACES_DELETE_DAMAGED,
            path_parameters=_workspace_path(workspace_id),
            decode=TypeAdapter(PublicDamagedWorkspaceDeletionView).validate_json,
            call_options=call_options,
            body=request.model_dump(mode="json"),
        )

    async def patch_context_metadata(
        self,
        context_id: ContextId,
        request: ContextMetadataPatchRequest,
        *,
        call_options: ClientCallOptions,
    ) -> Result[ContextMetadataView, RemoteFailure]:
        return await self._request(
            operations.CONTEXTS_PATCH_METADATA,
            path_parameters=_context_path(context_id),
            decode=TypeAdapter(ContextMetadataView).validate_json,
            call_options=call_options,
            body=request.model_dump(mode="json", exclude_unset=True),
        )

    async def respond_to_interaction(
        self,
        context_id: ContextId,
        reply: InteractionReply,
        *,
        call_options: ClientCallOptions,
    ) -> Result[InteractionResult, RemoteFailure]:
        return await self._request(
            operations.INTERACTIONS_RESPOND,
            path_parameters=_context_path(context_id),
            decode=TypeAdapter(InteractionResult).validate_json,
            call_options=call_options,
            body=reply.model_dump(mode="json"),
        )

    async def review_authorization_block(
        self,
        context_id: ContextId,
        review: AuthorizationBlockReview,
        *,
        call_options: ClientCallOptions,
    ) -> Result[AuthorizationReviewReceipt, RemoteFailure]:
        return await self._request(
            operations.INTERACTIONS_REVIEW_BLOCK,
            path_parameters=_context_path(context_id),
            decode=TypeAdapter(AuthorizationReviewReceipt).validate_json,
            call_options=call_options,
            body=review.model_dump(mode="json"),
        )

    async def list_channels(
        self, context_id: ContextId, *, call_options: ClientCallOptions
    ) -> Result[ChannelListResponse, RemoteFailure]:
        return await self._request(
            operations.CHANNELS_LIST,
            path_parameters=_context_path(context_id),
            decode=TypeAdapter(ChannelListResponse).validate_json,
            call_options=call_options,
        )

    async def send_message(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: MessageRequest,
        *,
        call_options: ClientCallOptions,
    ) -> Result[MessageReceipt, RemoteFailure]:
        return await self._request(
            operations.CHANNELS_SEND,
            path_parameters={
                **_context_path(context_id),
                "channel_id": str(channel_id),
            },
            decode=TypeAdapter(MessageReceipt).validate_json,
            call_options=call_options,
            body=request.model_dump(mode="json"),
        )

    async def list_messages(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        limit: int,
        cursor: str | None,
        sender: str | None,
        kind: str | None,
        *,
        call_options: ClientCallOptions,
    ) -> Result[ChannelMessagePage, RemoteFailure]:
        return await self._request(
            operations.CHANNELS_MESSAGES,
            path_parameters={
                **_context_path(context_id),
                "channel_id": str(channel_id),
            },
            decode=TypeAdapter(ChannelMessagePage).validate_json,
            call_options=call_options,
            params=_query(limit=limit, cursor=cursor, sender=sender, kind=kind),
        )

    async def reply_thread(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        anchor: str,
        limit: int,
        cursor: str | None,
        *,
        call_options: ClientCallOptions,
    ) -> Result[ChannelReplyThreadPage, RemoteFailure]:
        return await self._request(
            operations.CHANNELS_REPLY_THREAD,
            path_parameters={
                **_context_path(context_id),
                "channel_id": str(channel_id),
            },
            decode=TypeAdapter(ChannelReplyThreadPage).validate_json,
            call_options=call_options,
            params=_query(anchor=anchor, limit=limit, cursor=cursor),
        )

    async def rename_channel(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: RenameChannelRequest,
        *,
        call_options: ClientCallOptions,
    ) -> Result[Channel, RemoteFailure]:
        return await self._request(
            operations.CHANNELS_RENAME,
            path_parameters={
                **_context_path(context_id),
                "channel_id": str(channel_id),
            },
            decode=TypeAdapter(Channel).validate_json,
            call_options=call_options,
            body=request.model_dump(mode="json"),
        )

    async def mark_seen(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        request: MarkChannelSeenRequest,
        *,
        call_options: ClientCallOptions,
    ) -> Result[ChannelSeen, RemoteFailure]:
        return await self._request(
            operations.CHANNELS_SEEN,
            path_parameters={
                **_context_path(context_id),
                "channel_id": str(channel_id),
            },
            decode=TypeAdapter(ChannelSeen).validate_json,
            call_options=call_options,
            body=request.model_dump(mode="json"),
        )

    async def open_channel_stream(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        after_cursor: MessageLogCursor | None,
        call_options: ClientCallOptions,
    ) -> Result[AsyncIterator[ChannelEvent], RemoteFailure]:
        return await self._open_stream(
            operations.CHANNELS_EVENTS,
            path_parameters={
                **_context_path(context_id),
                "channel_id": str(channel_id),
            },
            params=_query(after_cursor=after_cursor),
            decode=_decode_channel_event,
            call_options=call_options,
        )

    async def list_events(
        self, context_id: ContextId, *, call_options: ClientCallOptions
    ) -> Result[ContextEventListResponse, RemoteFailure]:
        return await self._request(
            operations.LIST_EVENTS_API_V1_CONTEXTS_CONTEXT_ID_EVENTS_GET,
            path_parameters=_context_path(context_id),
            decode=TypeAdapter(ContextEventListResponse).validate_json,
            call_options=call_options,
        )

    async def unreadable_events(
        self, context_id: ContextId, *, call_options: ClientCallOptions
    ) -> Result[UnreadableContextEventListResponse, RemoteFailure]:
        return await self._request(
            operations.UNREADABLE_EVENTS_API_V1_CONTEXTS_CONTEXT_ID_EVENTS_UNREADABLE_GET,
            path_parameters=_context_path(context_id),
            decode=TypeAdapter(UnreadableContextEventListResponse).validate_json,
            call_options=call_options,
        )

    async def event_activity(
        self,
        context_id: ContextId,
        event_id: str | None,
        since: float | None,
        until: float | None,
        limit: int | None,
        before: str | None,
        *,
        call_options: ClientCallOptions,
    ) -> Result[EventActivityListResponse, RemoteFailure]:
        return await self._request(
            operations.EVENT_ACTIVITY_API_V1_CONTEXTS_CONTEXT_ID_EVENTS_ACTIVITY_GET,
            path_parameters=_context_path(context_id),
            decode=TypeAdapter(EventActivityListResponse).validate_json,
            call_options=call_options,
            params=_query(
                event_id=event_id,
                since=since,
                until=until,
                limit=limit,
                before=before,
            ),
        )

    async def event_schedule(
        self,
        context_id: ContextId,
        since: float,
        until: float,
        *,
        call_options: ClientCallOptions,
    ) -> Result[EventScheduleListResponse, RemoteFailure]:
        return await self._request(
            operations.EVENT_SCHEDULE_API_V1_CONTEXTS_CONTEXT_ID_EVENTS_SCHEDULE_GET,
            path_parameters=_context_path(context_id),
            decode=TypeAdapter(EventScheduleListResponse).validate_json,
            call_options=call_options,
            params=_query(since=since, until=until),
        )

    async def cancel_event(
        self, context_id: ContextId, event_id: str, *, call_options: ClientCallOptions
    ) -> Result[EventCancellation, RemoteFailure]:
        return await self._request(
            operations.CANCEL_EVENT_API_V1_CONTEXTS_CONTEXT_ID_EVENTS_EVENT_ID_CANCEL_POST,
            path_parameters={**_context_path(context_id), "event_id": event_id},
            decode=TypeAdapter(EventCancellation).validate_json,
            call_options=call_options,
        )

    async def list_backend_directories(
        self, path: str | None, *, call_options: ClientCallOptions
    ) -> Result[BackendDirectoryLevel, RemoteFailure]:
        return await self._request(
            operations.BACKEND_DIRECTORIES_API_V1_FILESYSTEM_DIRECTORIES_GET,
            path_parameters={},
            decode=TypeAdapter(BackendDirectoryLevel).validate_json,
            call_options=call_options,
            params=_query(path=path),
        )

    async def roots(
        self,
        context_id: ContextId,
        *,
        call_options: ClientCallOptions,
    ) -> Result[FilesystemRootsView, RemoteFailure]:
        return await self._request(
            operations.CONTEXT_ROOTS_API_V1_CONTEXTS_CONTEXT_ID_FILES_ROOTS_GET,
            path_parameters=_context_path(context_id),
            call_options=call_options,
            decode=TypeAdapter(FilesystemRootsView).validate_json,
        )

    async def tree(
        self,
        context_id: ContextId,
        root: FilesystemRoot,
        path: str,
        *,
        call_options: ClientCallOptions,
    ) -> Result[FilesystemTreeView, RemoteFailure]:
        return await self._request(
            operations.CONTEXT_TREE_API_V1_CONTEXTS_CONTEXT_ID_FILES_TREE_GET,
            path_parameters=_context_path(context_id),
            call_options=call_options,
            params=_query(root=root.value, path=path),
            decode=TypeAdapter(FilesystemTreeView).validate_json,
        )

    async def content(
        self,
        context_id: ContextId,
        root: FilesystemRoot,
        path: str,
        *,
        call_options: ClientCallOptions,
    ) -> Result[FileContent, RemoteFailure]:
        return await self._read_file(
            operations.CONTEXT_CONTENT_API_V1_CONTEXTS_CONTEXT_ID_FILES_CONTENT_GET,
            path_parameters=_context_path(context_id),
            call_options=call_options,
            params=_query(root=root.value, path=path),
        )

    async def read_resource(
        self,
        context_id: ContextId,
        resource_id: str,
        *,
        call_options: ClientCallOptions,
    ) -> Result[FileContent, RemoteFailure]:
        return await self._read_file(
            operations.RESOURCE_API_V1_CONTEXTS_CONTEXT_ID_RESOURCES_RESOURCE_ID_GET,
            path_parameters={**_context_path(context_id), "resource_id": resource_id},
            params=None,
            call_options=call_options,
        )

    async def upload(
        self,
        request: FileUploadRequest,
        *,
        context_id: ContextId | None,
        call_options: ClientCallOptions,
    ) -> Result[ResourceUploadResponse, RemoteFailure]:
        return await self._upload_file(
            operations.FILES_UPLOAD
            if context_id is None
            else operations.UPLOAD_API_V1_CONTEXTS_CONTEXT_ID_UPLOAD_POST,
            request,
            path_parameters={} if context_id is None else _context_path(context_id),
            decode=TypeAdapter(ResourceUploadResponse).validate_json,
            call_options=call_options,
        )

    async def list_task_permissions(
        self,
        *,
        call_options: ClientCallOptions,
    ) -> Result[PublicTaskPermissionsView, RemoteFailure]:
        return await self._request(
            operations.PERMISSIONS_LIST_TASK_PERMISSIONS,
            path_parameters={},
            call_options=call_options,
            decode=TypeAdapter(PublicTaskPermissionsView).validate_json,
        )

    async def revoke_task_permission(
        self,
        context_id: ContextId,
        request: RevokeTaskPermissionRequest,
        *,
        call_options: ClientCallOptions,
    ) -> Result[TaskPermissionRevokeReceipt, RemoteFailure]:
        return await self._request(
            operations.PERMISSIONS_REVOKE_TASK_PERMISSION,
            path_parameters=_context_path(context_id),
            call_options=call_options,
            body=request.model_dump(mode="json"),
            decode=TypeAdapter(TaskPermissionRevokeReceipt).validate_json,
        )

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._client.aclose()
