"""The calls a command makes on one Context, in this process or over HTTP."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable, Sequence
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from perdura.abi.context import ContextControlAction
from perdura.abi.json import JsonObject
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryError,
    BoundaryProblem,
    TimeoutBoundaryError,
    ValidationBoundaryError,
)
from perdura.cli.local_call import (
    local_call_context,
    local_mutation_context,
)
from perdura.cli.local_im_profile import LocalIMProfileInput, load_local_im_profile
from perdura.cli.session_protocol import (
    context_creation_request,
)
from perdura.contracts.messaging.cursor import (
    MessageLogCursor,
)
from perdura.contracts.public.channels.commands import MessageRequest
from perdura.contracts.public.context_creation import (
    ContextCreated,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
)
from perdura.sdk import (
    ChannelId as RemoteChannelId,
)
from perdura.sdk import (
    Client,
    RemoteFailure,
    RemoteProblem,
    RemoteProblemKind,
)
from perdura.sdk import (
    ContextCreateRequest as RemoteContextCreateRequest,
)
from perdura.sdk import (
    ContextId as RemoteContextId,
)
from perdura.sdk import (
    IdempotencyKey as RemoteIdempotencyKey,
)
from perdura.sdk import (
    MessageLogCursor as RemoteMessageLogCursor,
)
from perdura.sdk import (
    MessageRequest as RemoteMessageRequest,
)
from perdura.sdk import (
    PublicContextControlRequest as RemoteContextControlRequest,
)
from returns.result import Failure, Result, Success

if TYPE_CHECKING:
    from perdura.app.application_services import (
        ApplicationServices,
    )

type SessionFailure = BoundaryError | RemoteFailure

# How far back a command looks for the Agent's last message.
_RECENT_MESSAGES = 50


def _refused(message: str) -> Failure[ValidationBoundaryError]:
    return Failure(ValidationBoundaryError(problem=BoundaryProblem(message=message)))


class JsonView(Protocol):
    def model_dump(self) -> dict[str, object]: ...


class _ContextStateView(JsonView, Protocol):
    @property
    def control_revision(self) -> int: ...


class _ContextStartedView(Protocol):
    @property
    def context_id(self) -> str: ...
    @property
    def channel_id(self) -> str: ...
    @property
    def message_cursor(self) -> str: ...


class _ChannelView(Protocol):
    @property
    def channel_id(self) -> str: ...
    @property
    def is_default(self) -> bool: ...


class _MessageReceiptView(Protocol):
    @property
    def message_id(self) -> str: ...


class _ChannelEventView(JsonView, Protocol):
    @property
    def kind(self) -> StrEnum: ...
    @property
    def cursor(self) -> str | None: ...


class CompletionReading(JsonView, Protocol):
    @property
    def stop(self) -> StrEnum | None: ...


class _ContextRow(Protocol):
    @property
    def context_id(self) -> str: ...
    @property
    def layer(self) -> StrEnum: ...


class SessionClient(ABC):
    """The calls a command makes; a transport states each, the caller joins them."""

    @abstractmethod
    async def start(
        self,
        task: str,
        spec: JsonObject,
        *,
        im_profile: LocalIMProfileInput | None = None,
        idempotency_key: IdempotencyKey,
    ) -> Result[_ContextStartedView, SessionFailure]: ...

    @abstractmethod
    async def state(
        self, context_id: ContextId
    ) -> Result[_ContextStateView, SessionFailure]: ...

    @abstractmethod
    async def send_message(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        message: str,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[_MessageReceiptView, SessionFailure]: ...

    @abstractmethod
    async def open_stream(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        after_cursor: MessageLogCursor | None = None,
    ) -> Result[AsyncIterator[_ChannelEventView], SessionFailure]: ...

    @abstractmethod
    async def completion(
        self,
        context_id: ContextId,
        *,
        wait: bool,
        until_question: bool,
        message_id: str | None = None,
    ) -> Result[CompletionReading, SessionFailure]: ...

    async def until_stopped(
        self,
        context_id: ContextId,
        *,
        until_question: bool = False,
        message_id: str | None = None,
        on_timeout: Callable[[ContextId], None] | None = None,
    ) -> Result[CompletionReading, SessionFailure]:
        """A single observation has a deadline. The work continues past it."""
        while True:
            read = await self.completion(
                context_id,
                wait=True,
                until_question=until_question,
                message_id=message_id,
            )
            if not isinstance(read, Failure):
                return read
            error = read.failure()
            if not (
                isinstance(error, TimeoutBoundaryError)
                or (
                    isinstance(error, RemoteProblem)
                    and error.code is RemoteProblemKind.TIMEOUT
                )
            ):
                return read
            if on_timeout is not None:
                on_timeout(context_id)

    @abstractmethod
    async def recent_messages(
        self, context_id: ContextId, channel_id: ChannelId
    ) -> Result[Sequence[JsonView], SessionFailure]:
        """The latest messages of a Channel, newest first."""

    @abstractmethod
    async def _contexts(self) -> Result[Sequence[_ContextRow], SessionFailure]: ...

    @abstractmethod
    async def _channels(
        self, context_id: ContextId
    ) -> Result[Sequence[_ChannelView], SessionFailure]: ...

    @abstractmethod
    async def _stream_cursor(
        self, context_id: ContextId, channel_id: ChannelId
    ) -> Result[str, SessionFailure]: ...

    @abstractmethod
    async def _cancel_revision(
        self, context_id: ContextId, revision: int, idempotency_key: IdempotencyKey
    ) -> Result[object, SessionFailure]: ...

    async def attach(
        self, context_id: ContextId
    ) -> Result[_ContextStartedView, SessionFailure]:
        listed = await self._channels(context_id)
        if isinstance(listed, Failure):
            return Failure(listed.failure())
        default = [channel for channel in listed.unwrap() if channel.is_default]
        if len(default) != 1:
            return _refused("Context has no unique default operator Channel")
        channel_id = ChannelId(default[0].channel_id)
        cursor = await self._stream_cursor(context_id, channel_id)
        if isinstance(cursor, Failure):
            return Failure(cursor.failure())
        return Success(
            ContextCreated(
                context_id=context_id,
                channel_id=channel_id,
                message_cursor=MessageLogCursor(cursor.unwrap()),
            )
        )

    async def personal(self) -> Result[ContextId, SessionFailure]:
        listed = await self._contexts()
        if isinstance(listed, Failure):
            return Failure(listed.failure())
        for row in listed.unwrap():
            if row.layer.value == AgentRole.PERSONAL.value:
                return Success(ContextId(str(row.context_id)))
        return _refused("This Instance has no Personal yet")

    async def cancel(
        self, context_id: ContextId, *, idempotency_key: IdempotencyKey
    ) -> Result[object, SessionFailure]:
        state = await self.state(context_id)
        if isinstance(state, Failure):
            return Failure(state.failure())
        return await self._cancel_revision(
            context_id, state.unwrap().control_revision, idempotency_key
        )


class LocalSessionClient(SessionClient):
    def __init__(self, services: ApplicationServices) -> None:
        self._services = services

    async def start(
        self,
        task: str,
        spec: JsonObject,
        *,
        im_profile: LocalIMProfileInput | None = None,
        idempotency_key: IdempotencyKey,
    ) -> Result[_ContextStartedView, SessionFailure]:
        profile = None
        if im_profile is not None:
            loaded = load_local_im_profile(im_profile)
            if isinstance(loaded, Failure):
                return Failure(loaded.failure())
            profile = loaded.unwrap()
        return await self._services.context_creation.create(
            local_mutation_context(idempotency_key),
            context_creation_request(task, spec),
            im_profile=profile,
        )

    async def state(
        self, context_id: ContextId
    ) -> Result[_ContextStateView, SessionFailure]:
        return await self._services.contexts.scheduling(
            local_call_context(), context_id
        )

    async def send_message(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        message: str,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[_MessageReceiptView, SessionFailure]:
        return await self._services.channels.send_message(
            context_id,
            channel_id,
            MessageRequest(message=message),
            call_context=local_mutation_context(idempotency_key),
        )

    async def open_stream(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        after_cursor: MessageLogCursor | None = None,
    ) -> Result[AsyncIterator[_ChannelEventView], SessionFailure]:
        return await self._services.channels.open_stream(
            context_id,
            channel_id,
            after_cursor=after_cursor,
            call_context=local_call_context(),
        )

    async def completion(
        self,
        context_id: ContextId,
        *,
        wait: bool,
        until_question: bool,
        message_id: str | None = None,
    ) -> Result[CompletionReading, SessionFailure]:
        return await self._services.context_completion.observe(
            local_call_context(),
            context_id,
            wait=wait,
            until_question=until_question,
            message_id=None if message_id is None else MessageId(message_id),
        )

    async def recent_messages(
        self, context_id: ContextId, channel_id: ChannelId
    ) -> Result[Sequence[JsonView], SessionFailure]:
        page = await self._services.channels.list_messages(
            context_id,
            channel_id,
            limit=_RECENT_MESSAGES,
            call_context=local_call_context(),
        )
        return page.map(lambda messages: messages.messages)

    async def _contexts(self) -> Result[Sequence[_ContextRow], SessionFailure]:
        listed = await self._services.context_lifecycle.list_contexts(
            local_call_context()
        )
        return listed.map(lambda contexts: contexts.items)

    async def _channels(
        self, context_id: ContextId
    ) -> Result[Sequence[_ChannelView], SessionFailure]:
        return await self._services.channels.list_channels(
            context_id, call_context=local_call_context()
        )

    async def _stream_cursor(
        self, context_id: ContextId, channel_id: ChannelId
    ) -> Result[str, SessionFailure]:
        page = await self._services.channels.list_messages(
            context_id,
            channel_id,
            limit=1,
            cursor=None,
            call_context=local_call_context(),
        )
        return page.map(lambda messages: messages.stream_cursor)

    async def _cancel_revision(
        self, context_id: ContextId, revision: int, idempotency_key: IdempotencyKey
    ) -> Result[object, SessionFailure]:
        return await self._services.contexts.control(
            local_mutation_context(idempotency_key),
            context_id,
            action=ContextControlAction.CANCEL,
            expected_revision=revision,
        )


class RemoteSessionClient(SessionClient):
    def __init__(self, client: Client) -> None:
        self._client = client

    async def start(
        self,
        task: str,
        spec: JsonObject,
        *,
        im_profile: LocalIMProfileInput | None = None,
        idempotency_key: IdempotencyKey,
    ) -> Result[_ContextStartedView, SessionFailure]:
        if im_profile is not None:
            return _refused(
                "Local IM descriptor paths cannot cross a remote session boundary"
            )
        # An unset sandbox or approval is not a declaration on this run.
        wire = context_creation_request(task, spec).model_dump(mode="json")
        declared = wire.get("spec")
        if isinstance(declared, dict):
            for field_name in ("sandbox", "approval"):
                if declared.get(field_name) is None:
                    declared.pop(field_name, None)
        return await self._client.contexts.create(
            RemoteContextCreateRequest.model_validate(wire),
            idempotency_key=RemoteIdempotencyKey(str(idempotency_key)),
        )

    async def state(
        self, context_id: ContextId
    ) -> Result[_ContextStateView, SessionFailure]:
        return await self._client.contexts.state(RemoteContextId(str(context_id)))

    async def send_message(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        message: str,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[_MessageReceiptView, SessionFailure]:
        return await self._client.channels.send_message(
            RemoteContextId(str(context_id)),
            RemoteChannelId(str(channel_id)),
            RemoteMessageRequest(message=message),
            idempotency_key=RemoteIdempotencyKey(str(idempotency_key)),
        )

    async def open_stream(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        after_cursor: MessageLogCursor | None = None,
    ) -> Result[AsyncIterator[_ChannelEventView], SessionFailure]:
        return await self._client.channels.open_stream(
            RemoteContextId(str(context_id)),
            RemoteChannelId(str(channel_id)),
            after_cursor=None
            if after_cursor is None
            else RemoteMessageLogCursor(str(after_cursor)),
        )

    async def completion(
        self,
        context_id: ContextId,
        *,
        wait: bool,
        until_question: bool,
        message_id: str | None = None,
    ) -> Result[CompletionReading, SessionFailure]:
        return await self._client.contexts.completion(
            RemoteContextId(str(context_id)),
            wait=wait,
            until_question=until_question,
            message_id=message_id,
        )

    async def recent_messages(
        self, context_id: ContextId, channel_id: ChannelId
    ) -> Result[Sequence[JsonView], SessionFailure]:
        page = await self._client.channels.list_messages(
            RemoteContextId(str(context_id)),
            RemoteChannelId(str(channel_id)),
            limit=_RECENT_MESSAGES,
        )
        return page.map(lambda messages: messages.messages)

    async def _contexts(self) -> Result[Sequence[_ContextRow], SessionFailure]:
        listed = await self._client.contexts.list()
        return listed.map(lambda contexts: contexts.items)

    async def _channels(
        self, context_id: ContextId
    ) -> Result[Sequence[_ChannelView], SessionFailure]:
        listed = await self._client.channels.list_channels(
            RemoteContextId(str(context_id))
        )
        return listed.map(lambda channels: channels.root)

    async def _stream_cursor(
        self, context_id: ContextId, channel_id: ChannelId
    ) -> Result[str, SessionFailure]:
        page = await self._client.channels.list_messages(
            RemoteContextId(str(context_id)), RemoteChannelId(str(channel_id)), limit=1
        )
        return page.map(lambda messages: messages.stream_cursor)

    async def _cancel_revision(
        self, context_id: ContextId, revision: int, idempotency_key: IdempotencyKey
    ) -> Result[object, SessionFailure]:
        return await self._client.contexts.cancel(
            RemoteContextId(str(context_id)),
            RemoteContextControlRequest(expected_revision=revision),
            idempotency_key=RemoteIdempotencyKey(str(idempotency_key)),
        )


__all__ = (
    "CompletionReading",
    "JsonView",
    "LocalSessionClient",
    "RemoteSessionClient",
    "SessionClient",
    "SessionFailure",
)
