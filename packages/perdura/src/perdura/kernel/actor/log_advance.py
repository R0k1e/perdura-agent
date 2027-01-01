"""Body-free, best-effort wake hints for canonical MessageLog readers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from threading import RLock

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from perdura.abi.execution.syscall_wait import tell_waits_for_others
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.actor.log_advance_observer import (
    CommittedLogAdvanceObserver,
    LogAdvanceObserver,
    ObserverPublishFailure,
)
from perdura.primitive.identities import ContextId, LogPosition
from returns.result import Failure, Result, Success


class LogAdvanceSubscription:
    """One bounded notification stream; canonical content remains in the log."""

    def __init__(
        self,
        *,
        subscription_id: int,
        receiver: MemoryObjectReceiveStream[LogPosition],
        remove: LogAdvanceSubscriptionRemover,
    ) -> None:
        self._subscription_id = subscription_id
        self._receiver = receiver
        self._remove = remove
        self._closed = False

    async def receive(self) -> LogPosition:
        tell_waits_for_others()
        return await self._receiver.receive()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._remove(self._subscription_id)
        await self._receiver.aclose()


@dataclass(frozen=True, slots=True)
class ContextChanges:
    """Which owners advanced since the previous receive, never what changed."""

    contexts: frozenset[ContextId]
    # An advance of a log that belongs to no Context, such as the Instance log.
    unscoped: bool = False
    # The Message names each classified Context appended since the previous
    # receive. A Context in `contexts` without an entry advanced by a commit
    # whose Messages were not named, and a reader treats it as changed in full.
    message_names: Mapping[ContextId, frozenset[MessageName]] = field(
        default_factory=dict
    )


_NO_CHANGES = ContextChanges(frozenset())


class ContextChangeSubscription:
    """Coalesced change identities for one reader; no identity is ever dropped."""

    def __init__(
        self,
        *,
        subscription_id: int,
        receiver: MemoryObjectReceiveStream[None],
        remove: Callable[[int], None],
        take: Callable[[], ContextChanges],
    ) -> None:
        self._subscription_id = subscription_id
        self._receiver = receiver
        self._remove = remove
        self._take = take
        self._closed = False

    async def receive(self) -> ContextChanges:
        tell_waits_for_others()
        await self._receiver.receive()
        return self._take()

    def take_nowait(self) -> ContextChanges:
        """Return every change collected since the previous receive or take."""
        if self._closed:
            return _NO_CHANGES
        try:
            self._receiver.receive_nowait()
        except (anyio.WouldBlock, anyio.EndOfStream, anyio.ClosedResourceError):
            pass
        return self._take()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._remove(self._subscription_id)
        await self._receiver.aclose()


class _ChangeSink:
    def __init__(self, wake: MemoryObjectSendStream[None]) -> None:
        self.wake = wake
        self.contexts: set[ContextId] = set()
        self.unscoped = False
        self.names: dict[ContextId, set[MessageName]] = {}
        self.unclassified: set[ContextId] = set()


class LogAdvanceSubscriptionRemover:
    """Narrow synchronous removal capability owned by one hub."""

    def __init__(self, hub: LogAdvanceHub) -> None:
        self._hub = hub

    def __call__(self, subscription_id: int) -> None:
        self._hub._remove(subscription_id)


class LogAdvanceHub:
    """Fan out coalescing wake hints without transporting Message bodies."""

    def __init__(self, *, location: str) -> None:
        if not location.strip():
            raise ValueError("LogAdvanceHub: location must be non-empty")
        self._location = location
        self._lock = RLock()
        self._next_subscription_id = 1
        self._senders: dict[int, MemoryObjectSendStream[LogPosition]] = {}
        self._sinks: dict[int, _ChangeSink] = {}
        self._closed = False

    def subscribe(self) -> LogAdvanceSubscription:
        with self._lock:
            if self._closed:
                raise RuntimeError(
                    "LogAdvanceHub.subscribe: hub is closed; "
                    f"location={self._location!r}"
                )
            sender, receiver = anyio.create_memory_object_stream[LogPosition](1)
            subscription_id = self._next_subscription_id
            self._next_subscription_id += 1
            self._senders[subscription_id] = sender
        return LogAdvanceSubscription(
            subscription_id=subscription_id,
            receiver=receiver,
            remove=LogAdvanceSubscriptionRemover(self),
        )

    def subscribe_changes(self) -> ContextChangeSubscription:
        """Subscribe to which Context advanced, coalesced without loss."""

        with self._lock:
            if self._closed:
                raise RuntimeError(
                    "LogAdvanceHub.subscribe_changes: hub is closed; "
                    f"location={self._location!r}"
                )
            wake, receiver = anyio.create_memory_object_stream[None](1)
            subscription_id = self._next_subscription_id
            self._next_subscription_id += 1
            sink = _ChangeSink(wake)
            self._sinks[subscription_id] = sink

        def take() -> ContextChanges:
            with self._lock:
                if not sink.contexts and not sink.unscoped:
                    return _NO_CHANGES
                taken = ContextChanges(
                    frozenset(sink.contexts),
                    sink.unscoped,
                    {
                        context_id: frozenset(names)
                        for context_id, names in sink.names.items()
                        if context_id not in sink.unclassified
                    },
                )
                sink.contexts.clear()
                sink.unscoped = False
                sink.names.clear()
                sink.unclassified.clear()
            return taken

        return ContextChangeSubscription(
            subscription_id=subscription_id,
            receiver=receiver,
            remove=self._remove,
            take=take,
        )

    def scoped(self, context_id: ContextId) -> ContextLogAdvanceObserver:
        """An observer that publishes this hub's hints for one Context."""

        return ContextLogAdvanceObserver(self, context_id)

    def publish_for_context(
        self,
        context_id: ContextId,
        through_position: LogPosition,
        message_names: frozenset[MessageName] | None = None,
    ) -> Result[None, ObserverPublishFailure]:
        """Wake readers for one Context; names are None when the commit is unnamed."""

        return self._publish(
            through_position,
            context_id=context_id,
            mark=True,
            message_names=message_names,
        )

    def publish_backend(self) -> Result[None, ObserverPublishFailure]:
        """Wake readers for a Host administration change; it names no Context."""

        return self._publish(LogPosition(0), context_id=None, mark=False)

    def publish(
        self,
        through_position: LogPosition,
    ) -> Result[None, ObserverPublishFailure]:
        return self._publish(through_position, context_id=None, mark=True)

    def _publish(
        self,
        through_position: LogPosition,
        *,
        context_id: ContextId | None,
        mark: bool,
        message_names: frozenset[MessageName] | None = None,
    ) -> Result[None, ObserverPublishFailure]:
        with self._lock:
            if self._closed:
                return Failure(
                    ObserverPublishFailure(
                        location=self._location,
                        reason="log-advance hub is closed",
                        through_position=through_position,
                    )
                )
            senders = tuple(self._senders.items())
            sinks = tuple(self._sinks.items())
            if mark:
                for _, sink in sinks:
                    if context_id is None:
                        sink.unscoped = True
                    else:
                        sink.contexts.add(context_id)
                        if message_names is None:
                            sink.unclassified.add(context_id)
                        else:
                            sink.names.setdefault(context_id, set()).update(
                                message_names
                            )
        broken: list[int] = []
        for subscription_id, sender in senders:
            try:
                sender.send_nowait(through_position)
            except anyio.WouldBlock:
                continue
            except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                broken.append(subscription_id)
        for subscription_id, sink in sinks:
            try:
                sink.wake.send_nowait(None)
            except anyio.WouldBlock:
                continue
            except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                broken.append(subscription_id)
        if broken:
            with self._lock:
                for subscription_id in broken:
                    self._senders.pop(subscription_id, None)
                    self._sinks.pop(subscription_id, None)
        return Success(None)

    async def aclose(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            senders: tuple[
                MemoryObjectSendStream[LogPosition] | MemoryObjectSendStream[None], ...
            ] = (
                *self._senders.values(),
                *(sink.wake for sink in self._sinks.values()),
            )
            self._senders.clear()
            self._sinks.clear()
        for sender in senders:
            await sender.aclose()

    def _remove(self, subscription_id: int) -> None:
        with self._lock:
            self._senders.pop(subscription_id, None)
            self._sinks.pop(subscription_id, None)


class ContextLogAdvanceObserver:
    """Publish one Context's log advances with that Context's identity."""

    def __init__(self, hub: LogAdvanceHub, context_id: ContextId) -> None:
        self._hub = hub
        self._context_id = context_id

    def publish(
        self,
        through_position: LogPosition,
    ) -> Result[None, ObserverPublishFailure]:
        return self._hub.publish_for_context(self._context_id, through_position)

    def publish_committed(
        self,
        through_position: LogPosition,
        message_names: frozenset[MessageName],
    ) -> Result[None, ObserverPublishFailure]:
        return self._hub.publish_for_context(
            self._context_id, through_position, message_names
        )


__all__ = [
    "ContextChangeSubscription",
    "ContextChanges",
    "ContextLogAdvanceObserver",
    "LogAdvanceHub",
    "LogAdvanceSubscription",
]


class CombinedLogAdvanceObserver:
    """Publish one hint to every sink, owning Context first, diagnostics last."""

    def __init__(self, *observers: LogAdvanceObserver) -> None:
        if not observers:
            raise ValueError(
                "log_advance.py:CombinedLogAdvanceObserver: at least one "
                "observer is required"
            )
        self._observers = observers

    def publish(
        self,
        through_position: LogPosition,
    ) -> Result[None, ObserverPublishFailure]:
        # Every sink is published to even after one fails, so a broken
        # diagnostic sink cannot silence the owning Context's hint. The earliest
        # failure is reported because the observers are ordered by importance.
        results = tuple(
            observer.publish(through_position) for observer in self._observers
        )
        return next(
            (result for result in results if isinstance(result, Failure)),
            results[0],
        )

    def publish_committed(
        self,
        through_position: LogPosition,
        message_names: frozenset[MessageName],
    ) -> Result[None, ObserverPublishFailure]:
        """Name the committed Messages to the sinks that take names."""

        results = tuple(
            observer.publish_committed(through_position, message_names)
            if isinstance(observer, CommittedLogAdvanceObserver)
            else observer.publish(through_position)
            for observer in self._observers
        )
        return next(
            (result for result in results if isinstance(result, Failure)),
            results[0],
        )
