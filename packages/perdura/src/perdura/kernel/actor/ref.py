"""One bounded anyio-backed generic ActorRef mechanism."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from math import inf
from typing import Never, Protocol, runtime_checkable
from uuid import uuid4

import anyio
from anyio.streams.memory import MemoryObjectSendStream
from loguru import logger
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan
from perdura.abi.execution.syscall_budget import outside_the_syscall_ceiling
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.primitive.identities import ContextId, OperationId, StepId


@dataclass(frozen=True)
class ActorCaller:
    context_id: ContextId
    step_id: StepId | None = None
    operation_id: OperationId | None = None


_CALLER: ContextVar[ActorCaller | None] = ContextVar("actor_caller", default=None)


@contextmanager
def actor_caller(caller: ActorCaller) -> Iterator[None]:
    """Retain caller identity independently of nested tracing spans and targets."""
    token = _CALLER.set(caller)
    try:
        yield
    finally:
        _CALLER.reset(token)


class ActorRefError(RuntimeError):
    """Base failure for the process-local Actor reference boundary."""


class ActorClosedError(ActorRefError):
    """An ask targeted an Actor whose structured lifetime has ended."""


class ActorFaultedError(ActorRefError):
    """An ask targeted an Actor faulted by an unrecoverable write conflict."""


class ActorAdmissionTimeoutError(ActorRefError):
    """An ask could not enter the bounded mailbox before its deadline."""


class ActorReplyTimeoutError(ActorRefError):
    """An admitted ask did not start before its deadline."""


@runtime_checkable
class ActorRef[InputT, ReplyT](Protocol):
    """The sole typed process-local Actor reference contract."""

    async def ask(
        self,
        input_value: InputT,
        *,
        deadline: LocalDeadline,
        operation_deadline: LocalDeadline | None = None,
    ) -> ReplyT: ...


@dataclass(frozen=True)
class _ActorReply[ReplyT]:
    value: ReplyT


@dataclass(frozen=True)
class _ActorFailure:
    error: BaseException


type _ActorOutcome[ReplyT] = _ActorReply[ReplyT] | _ActorFailure


def _describe_outcome[ReplyT](outcome: _ActorOutcome[ReplyT]) -> str:
    if isinstance(outcome, _ActorFailure):
        return f"failure {type(outcome.error).__name__}"
    return f"reply {type(outcome.value).__name__}"


@dataclass
class _ActorRequestTrace:
    request_id: str
    actor_name: str
    deadline_at: float
    operation_deadline_at: float
    enqueued_at: float
    caller_context_id: str | None
    caller_step_id: str | None
    caller_operation_id: str | None
    trace_id: str | None
    command_name: str | None
    command_id: str | None
    admitted_at: float | None = None
    started_at: float | None = None
    finished_at: float | None = None
    replied_at: float | None = None
    cancellation_cause: str | None = None

    def facts(self) -> dict[str, str | float | None]:
        return {
            "request_id": self.request_id,
            "actor_name": self.actor_name,
            "deadline_at": self.deadline_at,
            "operation_deadline_at": self.operation_deadline_at,
            "caller_context_id": self.caller_context_id,
            "caller_step_id": self.caller_step_id,
            "caller_operation_id": self.caller_operation_id,
            "trace_id": self.trace_id,
            "command_name": self.command_name,
            "command_id": self.command_id,
            "enqueued_at": self.enqueued_at,
            "admitted_at": self.admitted_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "replied_at": self.replied_at,
            "cancellation_cause": self.cancellation_cause,
        }


def _request_trace(
    input_value: object,
    *,
    actor_name: str,
    deadline: LocalDeadline,
    operation_deadline: LocalDeadline,
) -> _ActorRequestTrace:
    span = trace.get_current_span()
    attributes = span.attributes if isinstance(span, ReadableSpan) else None

    def identity(name: str) -> str | None:
        value = None if attributes is None else attributes.get(name)
        return value if isinstance(value, str) else None

    context = span.get_span_context()
    caller = _CALLER.get()
    return _ActorRequestTrace(
        request_id=uuid4().hex,
        actor_name=actor_name,
        deadline_at=deadline.monotonic_at,
        operation_deadline_at=operation_deadline.monotonic_at,
        enqueued_at=anyio.current_time(),
        caller_context_id=(
            identity("perdura.context_id") if caller is None else str(caller.context_id)
        ),
        caller_step_id=(
            identity("perdura.step_id") if caller is None else caller.step_id
        ),
        caller_operation_id=(
            identity("perdura.operation_id") or identity("syscall.operation_id")
            if caller is None
            else caller.operation_id
        ),
        trace_id=format(context.trace_id, "032x") if context.is_valid else None,
        command_name=str(input_value.name)
        if isinstance(input_value, Command)
        else None,
        command_id=str(input_value.command_id)
        if isinstance(input_value, Command)
        else None,
    )


@dataclass
class _ActorEndpointState[ReplyT]:
    actor_name: str
    closed: bool = False
    fault: BaseException | None = None
    pending: dict[int, MemoryObjectSendStream[_ActorOutcome[ReplyT]]] = field(
        default_factory=dict
    )


@dataclass(frozen=True)
class ActorRequest[InputT, ReplyT]:
    """One private-mailbox request with an isolated one-shot reply stream."""

    actor_name: str
    input: InputT
    deadline: LocalDeadline
    operation_deadline: LocalDeadline
    _reply_send: MemoryObjectSendStream[_ActorOutcome[ReplyT]]
    _trace: _ActorRequestTrace
    _start_scope: anyio.CancelScope

    def _try_start(self) -> bool:
        now = anyio.current_time()
        if (
            now >= self.deadline.monotonic_at
            or self._start_scope.cancel_called
            or self._trace.cancellation_cause is not None
        ):
            return False
        # Dequeue transfers the request to the actor. Keep its caller attached
        # through settlement, even if the caller's surrounding scope cancels.
        self._start_scope.shield = True
        self._start_scope.deadline = inf
        if self._trace.admitted_at is None:
            self._trace.admitted_at = now
        self._trace.started_at = now
        return True

    async def reply(self, value: ReplyT) -> None:
        await self._send_outcome(_ActorReply(value))

    async def fail(self, error: BaseException) -> None:
        await self._send_outcome(_ActorFailure(error))

    async def _send_outcome(self, outcome: _ActorOutcome[ReplyT]) -> None:
        self._trace.finished_at = anyio.current_time()
        try:
            self._reply_send.send_nowait(outcome)
            self._trace.replied_at = anyio.current_time()
        except (anyio.BrokenResourceError, anyio.ClosedResourceError):
            facts = self._trace.facts()
            logger.bind(actor_request=facts).warning(
                "Actor outcome reached no caller because the reply stream was "
                "already closed; location=kernel.actor.ref.ActorRequest._send_outcome "
                "actor_name={} outcome={} input_type={} deadline={} request={}",
                self.actor_name,
                _describe_outcome(outcome),
                type(self.input).__name__,
                self.deadline.monotonic_at,
                facts,
            )
            return
        finally:
            self._reply_send.close()


class _MailboxActorRef[InputT, ReplyT]:
    def __init__(
        self,
        send_stream: MemoryObjectSendStream[ActorRequest[InputT, ReplyT]],
        endpoint_state: _ActorEndpointState[ReplyT],
    ) -> None:
        self._send_stream = send_stream
        self._endpoint_state = endpoint_state

    def _raise_unavailable(self) -> Never:
        fault = self._endpoint_state.fault
        if fault is not None:
            raise ActorFaultedError(
                f"{self._endpoint_state.actor_name} is faulted and rejects new asks; "
                f"cause={type(fault).__name__}: {fault}"
            ) from fault
        raise ActorClosedError(
            f"{self._endpoint_state.actor_name} is closed and rejects new asks"
        )

    async def ask(
        self,
        input_value: InputT,
        *,
        deadline: LocalDeadline,
        operation_deadline: LocalDeadline | None = None,
    ) -> ReplyT:
        if self._endpoint_state.closed or self._endpoint_state.fault is not None:
            self._raise_unavailable()
        reply_send, reply_receive = anyio.create_memory_object_stream[
            _ActorOutcome[ReplyT]
        ](1)
        pending_key = id(reply_send)
        self._endpoint_state.pending[pending_key] = reply_send
        start_scope = anyio.CancelScope(deadline=deadline.monotonic_at)
        request = ActorRequest(
            actor_name=self._endpoint_state.actor_name,
            input=input_value,
            deadline=deadline,
            operation_deadline=operation_deadline or deadline,
            _reply_send=reply_send,
            _start_scope=start_scope,
            _trace=_request_trace(
                input_value,
                actor_name=self._endpoint_state.actor_name,
                deadline=deadline,
                operation_deadline=operation_deadline or deadline,
            ),
        )
        # Waiting on an Actor's reply is the runtime recording a Command, not
        # the work of a syscall provider that submitted it, so no provider's
        # ceiling runs while it is in flight (syscall_budget).
        with outside_the_syscall_ceiling():
            admitted = False
            outcome: _ActorOutcome[ReplyT] | None = None
            try:
                with reply_receive, start_scope:
                    await self._send_stream.send(request)
                    admitted = True
                    if request._trace.admitted_at is None:
                        request._trace.admitted_at = anyio.current_time()
                    outcome = await reply_receive.receive()
            except (
                anyio.BrokenResourceError,
                anyio.ClosedResourceError,
                anyio.EndOfStream,
            ):
                self._raise_unavailable()
            except anyio.get_cancelled_exc_class():
                request._trace.cancellation_cause = "caller_cancelled"
                raise
            finally:
                self._endpoint_state.pending.pop(pending_key, None)
                reply_send.close()
        if outcome is None:
            request._trace.cancellation_cause = (
                "start_deadline" if admitted else "admission_deadline"
            )
            facts = request._trace.facts()
            logger.bind(actor_request=facts).warning(
                "Actor ask expired before starting; actor_name={} request={}",
                request.actor_name,
                facts,
            )
            error_type = (
                ActorReplyTimeoutError if admitted else ActorAdmissionTimeoutError
            )
            stage = "start" if admitted else "admission"
            raise error_type(
                f"{request.actor_name} {stage} timed out; "
                f"deadline={deadline.monotonic_at!r} request_id={request._trace.request_id}"
            )
        if isinstance(outcome, _ActorFailure):
            raise outcome.error
        return outcome.value


class ActorMailbox[InputT, ReplyT]:
    """Bounded mailbox owned by one structured Actor lifetime."""

    def __init__(self, *, actor_name: str, capacity: int) -> None:
        if capacity < 1:
            raise ValueError(
                "ActorMailbox.__init__: capacity must be >= 1; "
                f"actor_name={actor_name!r} capacity={capacity}"
            )
        if not actor_name:
            raise ValueError("ActorMailbox.__init__: actor_name must be non-empty")
        send_stream, receive_stream = anyio.create_memory_object_stream[
            ActorRequest[InputT, ReplyT]
        ](capacity)
        self._capacity = capacity
        self._send_stream = send_stream
        self._receive_stream = receive_stream
        self._endpoint_state = _ActorEndpointState[ReplyT](actor_name=actor_name)
        self._ref = _MailboxActorRef(send_stream, self._endpoint_state)

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def ref(self) -> ActorRef[InputT, ReplyT]:
        return self._ref

    @property
    def fault_cause(self) -> BaseException | None:
        """The unrecoverable error that faulted this mailbox, if any.

        A read-only diagnostic escape hatch: production ask() traffic never
        needs this, but a health or diagnostic source that must distinguish
        "faulted" from merely "no Jobs yet" cannot do so by reading actor
        state alone, because a faulted actor's last committed state looks
        identical to a healthy one's.
        """

        return self._endpoint_state.fault

    @property
    def has_requests(self) -> bool:
        """Whether anyone still waits for an answer, queued or being served."""

        return bool(self._endpoint_state.pending)

    async def receive(self) -> ActorRequest[InputT, ReplyT]:
        while True:
            request = await self._receive_stream.receive()
            if request._try_start():
                return request

    async def fault(self, error: BaseException) -> None:
        self._endpoint_state.fault = error
        await self.close()

    async def close_ingress(self) -> None:
        self._endpoint_state.closed = True
        await self._send_stream.aclose()

    async def close(self) -> None:
        self.end()
        await self._receive_stream.aclose()

    def end(self) -> None:
        """Take nothing more and answer everyone who still waits.

        Whoever serves the mailbox calls this on its way out, also when it is
        cancelled, so it awaits nothing. The caller of a started request waits
        under a shield: without an answer it would wait for ever, and with it
        the lifetime both may stand in. A started request may have taken effect.
        """

        self._endpoint_state.closed = True
        self._send_stream.close()
        name = self._endpoint_state.actor_name
        unknown = "whether this ask took effect is not known here"
        fault = self._endpoint_state.fault
        answer: BaseException = (
            ActorClosedError(f"{name} has closed; {unknown}")
            if fault is None
            else ActorFaultedError(
                f"{name} has faulted; {unknown}; cause={type(fault).__name__}: {fault}"
            )
        )
        for reply_send in tuple(self._endpoint_state.pending.values()):
            with suppress(
                anyio.BrokenResourceError, anyio.ClosedResourceError, anyio.WouldBlock
            ):
                reply_send.send_nowait(_ActorFailure(answer))
            reply_send.close()
        # An ask that waits for room in the mailbox is refused.
        self._receive_stream.close()


__all__ = [
    "ActorAdmissionTimeoutError",
    "ActorCaller",
    "ActorClosedError",
    "ActorFaultedError",
    "ActorMailbox",
    "ActorRef",
    "ActorRefError",
    "ActorReplyTimeoutError",
    "ActorRequest",
    "actor_caller",
]
