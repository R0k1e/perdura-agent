"""Structured NDJSON CLI session adapter over local and remote application APIs."""

from __future__ import annotations

import json
import signal
import sys
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

import anyio
import anyio.to_thread
from anyio.abc import TaskGroup
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from loguru import logger
from perdura.abi.context import ContextControlAction
from perdura.abi.json import JsonObject
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    BoundarySourcePlane,
    BoundaryTraceContext,
    ConflictBoundaryError,
    ForbiddenBoundaryError,
    IdempotencyConflictBoundaryError,
    InternalBoundaryError,
    MutationCallContext,
    NotFoundBoundaryError,
    RateLimitedBoundaryError,
    TimeoutBoundaryError,
    UnauthenticatedBoundaryError,
    UnavailableBoundaryError,
    ValidationBoundaryError,
)
from perdura.cli.context import RemoteClientFactory
from perdura.cli.local_im_profile import LocalIMProfileInput, load_local_im_profile
from perdura.cli.mcp_eager_activation import resolve_mcp_eager_activation
from perdura.cli.protocol_stdout import protocol_stdout, reserve_protocol_stdout
from perdura.cli.session_protocol import (
    SESSION_INPUT_ADAPTER,
    MessageAcceptedOutput,
    MessageReceivedOutput,
    MessageSendInput,
    SessionAttachedOutput,
    SessionAttachInput,
    SessionBindingPhase,
    SessionCancelInput,
    SessionCancelledOutput,
    SessionErrorCode,
    SessionErrorOutput,
    SessionFinishedOutput,
    SessionFinishInput,
    SessionInput,
    SessionOutput,
    SessionRequestId,
    SessionStartedOutput,
    SessionStartInput,
    context_creation_request,
    encode_session_output,
)
from perdura.contracts.messaging.cursor import (
    MessageLogCursor,
    decode_message_log_cursor,
)
from perdura.contracts.public.channels.commands import MessageRequest
from perdura.contracts.public.context_creation import (
    ContextCreated,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CapabilityToken,
    ChannelId,
    ContextId,
    MessageId,
    PrincipalId,
    RequestId,
)
from perdura.sdk import (
    ChannelId as RemoteChannelId,
)
from perdura.sdk import (
    Client,
    RemoteFailure,
    RemoteProblem,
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
from perdura.sdk.errors import (
    ClientClosedTransportFailure,
    InvalidOptionsTransportFailure,
    ProtocolTransportFailure,
    TimeoutTransportFailure,
    UnavailableTransportFailure,
)
from pydantic import TypeAdapter, ValidationError
from returns.result import Failure, Result, Success
from transitions import Machine

if TYPE_CHECKING:
    from perdura.app.application_services import (
        ApplicationServices,
        ApplicationServicesFactory,
    )
    from perdura.app.backend_dashboard import BackendServerState

type SessionFailure = BoundaryError | RemoteFailure

_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)


def _with_default_mcp_eager_activation(spec: JsonObject) -> JsonObject:
    """Apply the same `mcp_eager_activation` inference the `run`/`session`
    CLI flags apply, at the one point every `SessionStartInput.spec` passes
    through before a Context is created. A session `spec` is one JSON object the
    caller assembles directly (there is no separate `--mcp-servers` CLI
    flag to infer from here), so `mcp_servers`/`mcp_eager_activation` being
    absent or explicit is read straight off the dict rather than from argv.
    """

    declared = spec.get("mcp_eager_activation")
    resolved = resolve_mcp_eager_activation(
        mcp_servers=spec.get("mcp_servers"),
        # A `spec` value is ordinary JSON, so the declared flag is narrowed to
        # the `bool | None` the resolver accepts rather than passed through as
        # a `JsonValue`: any non-boolean spelling is no declaration at all and
        # leaves the inference to `mcp_servers`, exactly as an absent key does.
        mcp_eager_activation=declared if isinstance(declared, bool) else None,
    )
    if resolved is None:
        return spec
    return {**spec, "mcp_eager_activation": resolved}


def _application_call_context(
    *,
    capabilities: frozenset[CapabilityToken] = frozenset(),
) -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId(uuid4().hex),
        principal_id=PrincipalId("local-cli"),
        capabilities=capabilities,
        source_plane=BoundarySourcePlane.LOCAL_CLI,
        trace_context=BoundaryTraceContext(),
    )


def _application_mutation_context(
    idempotency_key: IdempotencyKey,
    *,
    capabilities: frozenset[CapabilityToken] = frozenset(),
) -> MutationCallContext:
    return MutationCallContext(
        call=_application_call_context(capabilities=capabilities),
        idempotency_key=idempotency_key,
    )


def _failure_description(error: SessionFailure) -> tuple[str, str]:
    if isinstance(error, RemoteProblem):
        return error.code.value, error.message
    if isinstance(error, InternalBoundaryError):
        return error.kind.value, error.message
    if isinstance(
        error,
        ValidationBoundaryError
        | UnauthenticatedBoundaryError
        | ForbiddenBoundaryError
        | NotFoundBoundaryError
        | ConflictBoundaryError
        | IdempotencyConflictBoundaryError
        | RateLimitedBoundaryError
        | UnavailableBoundaryError
        | TimeoutBoundaryError,
    ):
        return error.kind.value, error.problem.message
    if isinstance(
        error,
        InvalidOptionsTransportFailure
        | ClientClosedTransportFailure
        | TimeoutTransportFailure
        | UnavailableTransportFailure
        | ProtocolTransportFailure,
    ):
        return error.kind.value, error.message
    raise TypeError(
        "cli_session._failure_description: unsupported failure; "
        f"failure_type={type(error).__qualname__!r}"
    )


class _JsonView(Protocol):
    def model_dump(self) -> dict[str, object]: ...


class _ContextStartedView(Protocol):
    @property
    def context_id(self) -> str: ...
    @property
    def channel_id(self) -> str: ...
    @property
    def message_cursor(self) -> str: ...


class _MessageReceiptView(Protocol):
    @property
    def message_id(self) -> str: ...


class _ChannelEventView(_JsonView, Protocol):
    @property
    def kind(self) -> StrEnum: ...
    @property
    def cursor(self) -> str | None: ...


def _json_object(view: _JsonView) -> JsonObject:
    return _JSON_OBJECT_ADAPTER.validate_python(view.model_dump())


class _ContextPort(Protocol):
    async def start(
        self,
        task: str,
        spec: JsonObject,
        *,
        im_profile: LocalIMProfileInput | None = None,
        idempotency_key: IdempotencyKey,
    ) -> Result[_ContextStartedView, SessionFailure]: ...
    async def result(
        self,
        context_id: ContextId,
        *,
        wait_for_result: bool = False,
    ) -> Result[_JsonView, SessionFailure]: ...
    async def attach(
        self,
        context_id: ContextId,
    ) -> Result[_ContextStartedView, SessionFailure]: ...
    async def cancel(
        self,
        context_id: ContextId,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[object, SessionFailure]: ...


class _ChannelPort(Protocol):
    async def send_message(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        message: str,
        *,
        idempotency_key: IdempotencyKey,
    ) -> Result[_MessageReceiptView, SessionFailure]: ...
    async def open_stream(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        after_cursor: MessageLogCursor | None = None,
    ) -> Result[AsyncIterator[_ChannelEventView], SessionFailure]: ...


class SessionClient(Protocol):
    @property
    def contexts(self) -> _ContextPort: ...
    @property
    def channels(self) -> _ChannelPort: ...


class _ApplicationContexts:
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
            _application_mutation_context(idempotency_key),
            context_creation_request(task, spec),
            im_profile=profile,
        )

    async def result(
        self,
        context_id: ContextId,
        *,
        wait_for_result: bool = False,
    ) -> Result[_JsonView, SessionFailure]:
        return await self._services.context_completion.observe(
            _application_call_context(),
            context_id,
            wait_for_result=wait_for_result,
        )

    async def attach(
        self, context_id: ContextId
    ) -> Result[_ContextStartedView, SessionFailure]:
        result = await self._services.channels.list_channels(
            context_id, call_context=_application_call_context()
        )
        if isinstance(result, Failure):
            return Failure(result.failure())
        channels = [channel for channel in result.unwrap() if channel.is_default]
        if len(channels) != 1:
            return Failure(
                ValidationBoundaryError(
                    problem=BoundaryProblem(
                        message="Context has no unique default operator Channel"
                    )
                )
            )
        channel = channels[0]
        page = await self._services.channels.list_messages(
            context_id,
            channel.channel_id,
            limit=1,
            cursor=None,
            call_context=_application_call_context(),
        )
        if isinstance(page, Failure):
            return Failure(page.failure())
        return Success(
            ContextCreated(
                context_id=context_id,
                channel_id=channel.channel_id,
                message_cursor=page.unwrap().stream_cursor,
            )
        )

    async def cancel(
        self, context_id: ContextId, *, idempotency_key: IdempotencyKey
    ) -> Result[object, SessionFailure]:
        state = await self._services.contexts.scheduling(
            _application_call_context(), context_id
        )
        if isinstance(state, Failure):
            return Failure(state.failure())
        return await self._services.contexts.control(
            _application_mutation_context(idempotency_key),
            context_id,
            action=ContextControlAction.CANCEL,
            expected_revision=state.unwrap().control_revision,
        )


class _ApplicationChannels:
    def __init__(self, services: ApplicationServices) -> None:
        self._services = services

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
            call_context=_application_mutation_context(idempotency_key),
        )

    async def open_stream(
        self,
        context_id: ContextId,
        channel_id: ChannelId,
        *,
        after_cursor: MessageLogCursor | None = None,
    ) -> Result[AsyncIterator[_ChannelEventView], SessionFailure]:
        result = await self._services.channels.open_stream(
            context_id,
            channel_id,
            after_cursor=after_cursor,
            call_context=_application_call_context(),
        )
        if isinstance(result, Failure):
            return Failure(result.failure())
        return Success(result.unwrap())


class _ApplicationSessionClient:
    def __init__(self, services: ApplicationServices) -> None:
        self.contexts: _ContextPort = _ApplicationContexts(services)
        self.channels: _ChannelPort = _ApplicationChannels(services)


class _RemoteContexts:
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
            return Failure(
                ValidationBoundaryError(
                    problem=BoundaryProblem(
                        message="Local IM descriptor paths cannot cross a remote session boundary"
                    )
                )
            )
        request = context_creation_request(task, spec)
        # An unset sandbox or approval is not a declaration on this run.
        wire = request.model_dump(mode="json")
        declared = wire.get("spec")
        if isinstance(declared, dict):
            for field_name in ("sandbox", "approval"):
                if declared.get(field_name) is None:
                    declared.pop(field_name, None)
        return await self._client.contexts.create(
            RemoteContextCreateRequest.model_validate(wire),
            idempotency_key=RemoteIdempotencyKey(str(idempotency_key)),
        )

    async def result(
        self,
        context_id: ContextId,
        *,
        wait_for_result: bool = False,
    ) -> Result[_JsonView, SessionFailure]:
        return await self._client.contexts.completion(
            RemoteContextId(str(context_id)), wait_for_result=wait_for_result
        )

    async def attach(
        self, context_id: ContextId
    ) -> Result[_ContextStartedView, SessionFailure]:
        result = await self._client.channels.list_channels(
            RemoteContextId(str(context_id))
        )
        if isinstance(result, Failure):
            return Failure(result.failure())
        channels = [channel for channel in result.unwrap().root if channel.is_default]
        if len(channels) != 1:
            return Failure(
                ValidationBoundaryError(
                    problem=BoundaryProblem(
                        message="Context has no unique default operator Channel"
                    )
                )
            )
        channel = channels[0]
        page = await self._client.channels.list_messages(
            RemoteContextId(str(context_id)),
            RemoteChannelId(channel.channel_id),
            limit=1,
        )
        if isinstance(page, Failure):
            return Failure(page.failure())
        return Success(
            ContextCreated(
                context_id=context_id,
                channel_id=ChannelId(channel.channel_id),
                message_cursor=MessageLogCursor(page.unwrap().stream_cursor),
            )
        )

    async def cancel(
        self, context_id: ContextId, *, idempotency_key: IdempotencyKey
    ) -> Result[object, SessionFailure]:
        target = RemoteContextId(str(context_id))
        state = await self._client.contexts.state(target)
        if isinstance(state, Failure):
            return Failure(state.failure())
        return await self._client.contexts.cancel(
            target,
            RemoteContextControlRequest(
                expected_revision=state.unwrap().control_revision
            ),
            idempotency_key=RemoteIdempotencyKey(str(idempotency_key)),
        )


class _RemoteChannels:
    def __init__(self, client: Client) -> None:
        self._client = client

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
        result = await self._client.channels.open_stream(
            RemoteContextId(str(context_id)),
            RemoteChannelId(str(channel_id)),
            after_cursor=None
            if after_cursor is None
            else RemoteMessageLogCursor(str(after_cursor)),
        )
        if isinstance(result, Failure):
            return Failure(result.failure())
        return Success(result.unwrap())


class _RemoteSessionClient:
    def __init__(self, client: Client) -> None:
        self.contexts: _ContextPort = _RemoteContexts(client)
        self.channels: _ChannelPort = _RemoteChannels(client)


class _BindingTrigger(StrEnum):
    ACTIVATE = "activate"
    BEGIN_FINISH = "begin_finish"
    REJECT_FINISH = "reject_finish"
    BEGIN_CANCEL = "begin_cancel"
    CLOSE = "close"
    FAIL = "fail"


_BINDING_MACHINE = Machine(
    model=None,
    states=[phase.value for phase in SessionBindingPhase],
    initial=SessionBindingPhase.STARTING.value,
    auto_transitions=False,
)
_BINDING_MACHINE.add_transition(
    _BindingTrigger.ACTIVATE.value,
    SessionBindingPhase.STARTING.value,
    SessionBindingPhase.ACTIVE.value,
)
_BINDING_MACHINE.add_transition(
    _BindingTrigger.BEGIN_FINISH.value,
    SessionBindingPhase.ACTIVE.value,
    SessionBindingPhase.FINISHING.value,
)
_BINDING_MACHINE.add_transition(
    _BindingTrigger.REJECT_FINISH.value,
    SessionBindingPhase.FINISHING.value,
    SessionBindingPhase.ACTIVE.value,
)
_BINDING_MACHINE.add_transition(
    _BindingTrigger.BEGIN_CANCEL.value,
    SessionBindingPhase.ACTIVE.value,
    SessionBindingPhase.CANCELLING.value,
)
_BINDING_MACHINE.add_transition(
    _BindingTrigger.CLOSE.value,
    [SessionBindingPhase.FINISHING.value, SessionBindingPhase.CANCELLING.value],
    SessionBindingPhase.CLOSED.value,
)
_BINDING_MACHINE.add_transition(
    _BindingTrigger.FAIL.value,
    [
        SessionBindingPhase.ACTIVE.value,
        SessionBindingPhase.FINISHING.value,
        SessionBindingPhase.CANCELLING.value,
    ],
    SessionBindingPhase.FAILED.value,
)


def _transition_binding(
    phase: SessionBindingPhase,
    trigger: _BindingTrigger,
) -> SessionBindingPhase:
    transitions = _BINDING_MACHINE.get_transitions(
        trigger=trigger.value,
        source=phase.value,
    )
    if len(transitions) != 1:
        raise ValueError(
            "session.py:_transition_binding: invalid binding transition; "
            f"phase={phase.value!r}, trigger={trigger.value!r}"
        )
    return SessionBindingPhase(transitions[0].dest)


@dataclass
class _SessionBinding:
    context_id: ContextId
    channel_id: ChannelId
    cursor: MessageLogCursor
    start_request_id: SessionRequestId
    phase: SessionBindingPhase = SessionBindingPhase.STARTING
    stream_scope: anyio.CancelScope | None = None

    @property
    def identity(self) -> ContextId:
        return self.context_id

    def transition(self, trigger: _BindingTrigger) -> None:
        self.phase = _transition_binding(self.phase, trigger)


class _SessionAdapter:
    def __init__(
        self,
        *,
        client: SessionClient,
        output: MemoryObjectSendStream[SessionOutput],
    ) -> None:
        self._client = client
        self._output = output
        self._bindings: dict[ContextId, _SessionBinding] = {}
        self._workers: TaskGroup | None = None
        self.exit_code = 0

    def bind_workers(self, workers: TaskGroup) -> None:
        self._workers = workers

    async def emit(self, output: SessionOutput) -> None:
        await self._output.send(output)

    async def handle(self, request: SessionInput) -> None:
        if isinstance(request, SessionStartInput):
            await self._start(request)
            return
        if isinstance(request, SessionAttachInput):
            await self._attach(request)
            return
        if isinstance(request, MessageSendInput):
            await self._send_message(request)
            return
        if isinstance(request, SessionFinishInput):
            await self._finish(request)
            return
        await self._cancel(request)

    async def _start(self, request: SessionStartInput) -> None:
        spec = _with_default_mcp_eager_activation(request.spec)
        result = await self._client.contexts.start(
            request.task,
            spec,
            im_profile=request.im_profile,
            idempotency_key=IdempotencyKey(str(request.request_id)),
        )
        if isinstance(result, Failure):
            await self._emit_failure(
                request_id=request.request_id,
                context_id=None,
                binding=None,
                error=result.failure(),
            )
            return
        started = result.unwrap()
        context_id = ContextId(started.context_id)
        if context_id in self._bindings:
            await self.emit(
                SessionErrorOutput(
                    request_id=request.request_id,
                    context_id=context_id,
                    code=SessionErrorCode.INVALID_STATE,
                    message="The created Context is already bound in this process.",
                    binding_state=self._bindings[context_id].phase,
                )
            )
            return
        binding = _SessionBinding(
            context_id=context_id,
            channel_id=ChannelId(started.channel_id),
            cursor=MessageLogCursor(started.message_cursor),
            start_request_id=request.request_id,
        )
        binding.transition(_BindingTrigger.ACTIVATE)
        self._bindings[context_id] = binding
        await self.emit(
            SessionStartedOutput(
                request_id=request.request_id,
                context_id=context_id,
                channel_id=binding.channel_id,
                cursor=binding.cursor,
            )
        )
        if self._workers is None:
            raise RuntimeError(
                "session.py:_SessionAdapter._start: worker task group is not bound"
            )
        self._workers.start_soon(self._stream_messages, binding)

    async def _attach(self, request: SessionAttachInput) -> None:
        if request.context_id in self._bindings:
            await self.emit(
                SessionErrorOutput(
                    request_id=request.request_id,
                    context_id=request.context_id,
                    code=SessionErrorCode.INVALID_STATE,
                    message="Context is already bound in this process.",
                )
            )
            return
        result = await self._client.contexts.attach(request.context_id)
        if isinstance(result, Failure):
            await self._emit_failure(
                request_id=request.request_id,
                context_id=request.context_id,
                binding=None,
                error=result.failure(),
            )
            return
        described = result.unwrap()
        if request.after_cursor is not None:
            try:
                decode_message_log_cursor(
                    request.after_cursor,
                    context_id=request.context_id,
                    channel_id=ChannelId(described.channel_id),
                )
            except ValueError as error:
                await self.emit(
                    SessionErrorOutput(
                        request_id=request.request_id,
                        context_id=request.context_id,
                        code=SessionErrorCode.MALFORMED_INPUT,
                        message=str(error),
                    )
                )
                return
        binding = _SessionBinding(
            context_id=request.context_id,
            channel_id=ChannelId(described.channel_id),
            cursor=request.after_cursor or MessageLogCursor(described.message_cursor),
            start_request_id=request.request_id,
        )
        binding.transition(_BindingTrigger.ACTIVATE)
        self._bindings[request.context_id] = binding
        await self.emit(
            SessionAttachedOutput(
                request_id=request.request_id,
                context_id=request.context_id,
                channel_id=binding.channel_id,
                cursor=binding.cursor,
            )
        )
        if self._workers is None:
            raise RuntimeError("session worker task group is not bound")
        self._workers.start_soon(self._stream_messages, binding)

    async def _send_message(self, request: MessageSendInput) -> None:
        binding = await self._require_active_binding(
            request_id=request.request_id,
            context_id=request.context_id,
        )
        if binding is None:
            return
        result = await self._client.channels.send_message(
            binding.context_id,
            binding.channel_id,
            request.message,
            idempotency_key=IdempotencyKey(request.request_id),
        )
        if isinstance(result, Failure):
            await self._emit_failure(
                request_id=request.request_id,
                context_id=binding.context_id,
                binding=binding,
                error=result.failure(),
            )
            return
        receipt = result.unwrap()
        await self.emit(
            MessageAcceptedOutput(
                request_id=request.request_id,
                context_id=binding.context_id,
                message_id=MessageId(receipt.message_id),
            )
        )

    async def _finish(self, request: SessionFinishInput) -> None:
        binding = await self._require_active_binding(
            request_id=request.request_id,
            context_id=request.context_id,
        )
        if binding is None:
            return
        binding.transition(_BindingTrigger.BEGIN_FINISH)
        result = await self._client.contexts.result(
            binding.context_id, wait_for_result=True
        )
        if isinstance(result, Failure):
            binding.transition(_BindingTrigger.REJECT_FINISH)
            await self._emit_failure(
                request_id=request.request_id,
                context_id=binding.context_id,
                binding=binding,
                error=result.failure(),
            )
            return
        terminal_result = result.unwrap()
        self._close_binding(binding)
        await self.emit(
            SessionFinishedOutput(
                request_id=request.request_id,
                context_id=binding.context_id,
                result=_json_object(terminal_result),
            )
        )

    async def _cancel(self, request: SessionCancelInput) -> None:
        binding = await self._require_active_binding(
            request_id=request.request_id,
            context_id=request.context_id,
        )
        if binding is None:
            return
        binding.transition(_BindingTrigger.BEGIN_CANCEL)
        cancel_result = await self._client.contexts.cancel(
            binding.context_id,
            idempotency_key=IdempotencyKey(request.request_id),
        )
        if isinstance(cancel_result, Failure):
            binding.transition(_BindingTrigger.FAIL)
            self.exit_code = max(self.exit_code, 1)
            if binding.stream_scope is not None:
                binding.stream_scope.cancel()
            self._bindings.pop(binding.identity)
            await self._emit_failure(
                request_id=request.request_id,
                context_id=binding.context_id,
                binding=binding,
                error=cancel_result.failure(),
            )
            return
        result = await self._client.contexts.result(
            binding.context_id, wait_for_result=True
        )
        if isinstance(result, Failure):
            binding.transition(_BindingTrigger.FAIL)
            self.exit_code = max(self.exit_code, 1)
            if binding.stream_scope is not None:
                binding.stream_scope.cancel()
            self._bindings.pop(binding.identity)
            await self._emit_failure(
                request_id=request.request_id,
                context_id=binding.context_id,
                binding=binding,
                error=result.failure(),
            )
            return
        terminal_result = result.unwrap()
        self._close_binding(binding)
        await self.emit(
            SessionCancelledOutput(
                request_id=request.request_id,
                context_id=binding.context_id,
                result=_json_object(terminal_result),
            )
        )

    async def _require_active_binding(
        self,
        *,
        request_id: SessionRequestId,
        context_id: ContextId,
    ) -> _SessionBinding | None:
        binding = self._bindings.get(context_id)
        if binding is None:
            await self.emit(
                SessionErrorOutput(
                    request_id=request_id,
                    context_id=context_id,
                    code=SessionErrorCode.UNKNOWN_CONTEXT,
                    message="The Context is not bound in this session process.",
                )
            )
            return None
        if binding.phase is SessionBindingPhase.ACTIVE:
            return binding
        await self.emit(
            SessionErrorOutput(
                request_id=request_id,
                context_id=context_id,
                code=SessionErrorCode.INVALID_STATE,
                message="The Context binding does not accept this operation.",
                binding_state=binding.phase,
            )
        )
        return None

    async def _stream_messages(self, binding: _SessionBinding) -> None:
        if binding.phase is not SessionBindingPhase.ACTIVE:
            return
        with anyio.CancelScope() as stream_scope:
            binding.stream_scope = stream_scope
            result = await self._client.channels.open_stream(
                binding.context_id,
                binding.channel_id,
                after_cursor=binding.cursor,
            )
            if isinstance(result, Failure):
                failure_code, failure_message = _failure_description(result.failure())
                await self._terminate_transport_loss(
                    binding,
                    message=f"{failure_code}: {failure_message}",
                )
                return
            try:
                async for event in result.unwrap():
                    if event.kind.value != "message":
                        continue
                    if event.cursor is None:
                        await self._terminate_transport_loss(
                            binding,
                            message=(
                                "The message stream emitted an event without a cursor."
                            ),
                        )
                        return
                    binding.cursor = MessageLogCursor(event.cursor)
                    await self.emit(
                        MessageReceivedOutput(
                            context_id=binding.context_id,
                            event=_json_object(event),
                        )
                    )
            except Exception as error:
                if binding.phase is not SessionBindingPhase.ACTIVE:
                    return
                await self._terminate_transport_loss(
                    binding,
                    message=(
                        "The message stream terminated unexpectedly; "
                        f"error_type={type(error).__name__} error={error}"
                    ),
                )
                return
            if binding.phase is SessionBindingPhase.ACTIVE:
                await self._terminate_transport_loss(
                    binding,
                    message="The message stream ended before the Context binding closed.",
                )

    async def _terminate_transport_loss(
        self,
        binding: _SessionBinding,
        *,
        message: str,
    ) -> None:
        binding.transition(_BindingTrigger.FAIL)
        self.exit_code = max(self.exit_code, 1)
        await self.emit(
            SessionErrorOutput(
                request_id=None,
                context_id=binding.context_id,
                code=SessionErrorCode.TRANSPORT_LOSS,
                message=message,
                binding_state=binding.phase,
            )
        )
        cancel_result = await self._client.contexts.cancel(
            binding.context_id,
            idempotency_key=IdempotencyKey(
                f"transport-loss:{binding.start_request_id}"
            ),
        )
        if isinstance(cancel_result, Failure):
            error = cancel_result.failure()
            failure_code, failure_message = _failure_description(error)
            logger.error(
                "Session transport-loss cleanup failed context_id={} code={} reason={}",
                binding.context_id,
                failure_code,
                failure_message,
            )
        self._bindings.pop(binding.identity)
        await self.abort_active_contexts()
        if self._workers is not None:
            self._workers.cancel_scope.cancel()

    def _close_binding(self, binding: _SessionBinding) -> None:
        binding.transition(_BindingTrigger.CLOSE)
        if binding.stream_scope is not None:
            binding.stream_scope.cancel()
        self._bindings.pop(binding.identity)

    async def _emit_failure(
        self,
        *,
        request_id: SessionRequestId,
        context_id: ContextId | None,
        binding: _SessionBinding | None,
        error: SessionFailure,
    ) -> None:
        failure_code, failure_message = _failure_description(error)
        await self.emit(
            SessionErrorOutput(
                request_id=request_id,
                context_id=context_id,
                code=SessionErrorCode.APPLICATION_FAILURE,
                message=f"{failure_code}: {failure_message}",
                binding_state=binding.phase if binding is not None else None,
            )
        )

    async def abort_active_contexts(self) -> None:
        active_bindings = tuple(
            binding
            for binding in self._bindings.values()
            if binding.phase is SessionBindingPhase.ACTIVE
        )
        for binding in active_bindings:
            binding.transition(_BindingTrigger.BEGIN_CANCEL)
            cancel_result = await self._client.contexts.cancel(
                binding.context_id,
                idempotency_key=IdempotencyKey(
                    f"session-abort:{binding.start_request_id}"
                ),
            )
            if isinstance(cancel_result, Failure):
                binding.transition(_BindingTrigger.FAIL)
                self.exit_code = max(self.exit_code, 1)
                await self._emit_failure(
                    request_id=binding.start_request_id,
                    context_id=binding.context_id,
                    binding=binding,
                    error=cancel_result.failure(),
                )
                self._bindings.pop(binding.identity)
                continue
            if binding.stream_scope is not None:
                binding.stream_scope.cancel()
            binding.transition(_BindingTrigger.CLOSE)
            self._bindings.pop(binding.identity)

    def has_active_contexts(self) -> bool:
        return any(
            binding.phase is SessionBindingPhase.ACTIVE
            for binding in self._bindings.values()
        )


def _request_id_from_payload(payload: object) -> SessionRequestId | None:
    if not isinstance(payload, dict):
        return None
    request_id = payload.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        return None
    return SessionRequestId(request_id)


async def _read_requests(
    *,
    adapter: _SessionAdapter,
    input_lines: AsyncIterable[str],
) -> int:
    async for line in input_lines:
        stripped = line.strip()
        if not stripped:
            continue
        payload: object = None
        try:
            payload = json.loads(stripped)
            request = SESSION_INPUT_ADAPTER.validate_python(payload)
        except (json.JSONDecodeError, ValidationError):
            await adapter.emit(
                SessionErrorOutput(
                    request_id=_request_id_from_payload(payload),
                    code=SessionErrorCode.MALFORMED_INPUT,
                    message="Input is not a valid session protocol object.",
                )
            )
            continue
        await adapter.handle(request)
    if not adapter.has_active_contexts():
        return 0
    await adapter.abort_active_contexts()
    return 1


async def _serialize_outputs(
    outputs: MemoryObjectReceiveStream[SessionOutput],
    write_line: Callable[[str], Awaitable[None]],
) -> None:
    protocol_seq = 0
    async with outputs:
        async for output in outputs:
            protocol_seq += 1
            await write_line(encode_session_output(output, protocol_seq=protocol_seq))


async def _watch_process_signals(
    adapter: _SessionAdapter,
    workers: TaskGroup,
) -> None:
    with anyio.open_signal_receiver(signal.SIGINT, signal.SIGTERM) as signals:
        async for _received_signal in signals:
            adapter.exit_code = 1
            await adapter.abort_active_contexts()
            workers.cancel_scope.cancel()
            return


async def run_session_adapter(
    *,
    client: SessionClient,
    input_lines: AsyncIterable[str],
    write_line: Callable[[str], Awaitable[None]],
    watch_signals: bool = True,
) -> int:
    send_output, receive_output = anyio.create_memory_object_stream[SessionOutput](
        max_buffer_size=100
    )
    adapter = _SessionAdapter(client=client, output=send_output)
    async with anyio.create_task_group() as serializer_tasks:
        serializer_tasks.start_soon(
            _serialize_outputs,
            receive_output,
            write_line,
        )
        async with anyio.create_task_group() as workers:
            adapter.bind_workers(workers)
            if watch_signals:
                workers.start_soon(_watch_process_signals, adapter, workers)
            reader_exit_code = await _read_requests(
                adapter=adapter,
                input_lines=input_lines,
            )
            adapter.exit_code = max(adapter.exit_code, reader_exit_code)
            workers.cancel_scope.cancel()
        await send_output.aclose()
    return adapter.exit_code


async def _stdin_lines() -> AsyncIterator[str]:
    async_stdin = anyio.wrap_file(sys.stdin)
    async for line in async_stdin:
        yield line


def _write_stdout_line(line: str) -> None:
    stream = protocol_stdout()
    stream.write(f"{line}\n")
    stream.flush()


async def _write_stdout(line: str) -> None:
    await anyio.to_thread.run_sync(_write_stdout_line, line)


async def run_session_command(
    connect: str | None,
    *,
    application_factory: ApplicationServicesFactory,
    store_root: Path,
    instance_explicit: bool,
    backend_server_state: BackendServerState,
    remote_client_factory: RemoteClientFactory,
    api_token_file: Path | None = None,
) -> int:
    with reserve_protocol_stdout():
        if connect is not None and instance_explicit:
            await _write_stdout(
                encode_session_output(
                    SessionErrorOutput(
                        code=SessionErrorCode.INVALID_STATE,
                        message="--instance cannot be combined with session --connect.",
                    ),
                    protocol_seq=1,
                )
            )
            return 2
        if connect is None:
            if api_token_file is not None:
                await _write_stdout(
                    encode_session_output(
                        SessionErrorOutput(
                            code=SessionErrorCode.INVALID_STATE,
                            message="--api-token-file requires session --connect.",
                        ),
                        protocol_seq=1,
                    )
                )
                return 2
            async with application_factory.open(
                config=None,
                store_root=store_root,
                backend_server_state=backend_server_state,
            ) as services:
                return await run_session_adapter(
                    client=_ApplicationSessionClient(services),
                    input_lines=_stdin_lines(),
                    write_line=_write_stdout,
                )
        try:
            connection = remote_client_factory.connect(
                connect, token_file=api_token_file, instance_root=store_root
            )
        except (OSError, ValueError):
            await _write_stdout(
                encode_session_output(
                    SessionErrorOutput(
                        code=SessionErrorCode.INVALID_STATE,
                        message="The Instance API token file is missing or invalid; provide --api-token-file.",
                    ),
                    protocol_seq=1,
                )
            )
            return 2
        async with connection as client:
            return await run_session_adapter(
                client=_RemoteSessionClient(client),
                input_lines=_stdin_lines(),
                write_line=_write_stdout,
            )


__all__ = ("run_session_adapter", "run_session_command")
