"""Provider-agnostic idle-liveness guardrail for a streaming completion.

Every ``ILLMService.complete`` implementation whose transport can observe
individual response-stream chunks consumes its upstream event stream through
`iterate_with_idle_guard` rather than a bare ``async for``. It is the sole
implementation of the "lesser of the policy guardrail and the operation's
remaining time" idle-liveness rule; no provider adapter re-implements this control flow,
and no provider is exempt from it by name.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from enum import StrEnum, unique

import anyio
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.json import JsonValue

__all__ = [
    "HostIsStopping",
    "ProviderRequestStopped",
    "ProviderStop",
    "ProviderStreamIdleTimeout",
    "ProviderStreamWait",
    "bind_provider_stop",
    "ends_with_provider_stop",
    "iterate_with_idle_guard",
    "provider_stop_bound",
    "provider_stop_marked",
    "wait_for_provider_stop",
]

_PROVIDER_STOP: ContextVar[ProviderStop | None] = ContextVar(
    "perdura_provider_stop",
    default=None,
)


@unique
class ProviderStreamWait(StrEnum):
    """Which wait of a streaming attempt the idle guardrail bounded.

    The first chunk follows the provider's whole think-before-answering time;
    a later chunk follows one already received. A timeout states which one
    expired so the reader can tell a provider that never started streaming
    from one that stalled mid-answer.
    """

    FIRST_CHUNK = "first_chunk"
    NEXT_CHUNK = "next_chunk"


class ProviderStreamIdleTimeout(TimeoutError):
    """A streaming attempt received no chunk within the idle guardrail.

    Carries a ``.context`` mapping every provider adapter's own
    ``ProviderError`` construction merges in (the same pattern
    ``response_shape.py``'s ``provider_error_from_exception`` already
    applies generically via ``getattr(error, "context", {})``), so this is a
    ``TimeoutError`` subclass classified ``ProviderErrorCategory.TRANSPORT``/
    ``ProviderErrorCode.TIMEOUT`` by every adapter's existing
    ``except (TimeoutError, ...)`` handling with no further change there.
    """

    def __init__(
        self,
        *,
        model: str,
        provider: str,
        timeout_seconds: float,
        wait: ProviderStreamWait,
    ) -> None:
        super().__init__(
            f"{provider} streaming attempt received no chunk for "
            f"{timeout_seconds:.3f}s waiting for the {wait.value} (idle guardrail)"
        )
        self.context: dict[str, JsonValue] = {
            "timeout_owner": "transport",
            "transport_phase": "idle",
            "stream_wait": wait.value,
            "timeout_seconds": timeout_seconds,
            "model": model,
            "provider": provider,
        }


class ProviderRequestStopped(Exception):
    """This host's stop ended a model request before the provider answered it.

    The retry wrapper raises it in place of a result when the stop ends a
    request that is waiting to retry, in flight or not yet sent. The stop is
    not the provider's answer, so no ``ProviderError`` stands for it and no
    inference failure is reported; a caller that holds a Step leaves it open
    for the next start to recover.
    """


class ProviderStop:
    """One host's signal that provider waits should end.

    ``set`` is synchronous. It wakes every ``wait`` already blocked on this
    same loop: HTTP shutdown and a direct factory exit both call it from the
    loop that bound the signal. A waiter creates its event on that loop, so
    no second thread and no poll sits between the mark and the wake. Another
    host has another signal.
    """

    def __init__(self) -> None:
        self._marked = False
        self._waiters: list[anyio.Event] = []
        self._scopes: list[anyio.CancelScope] = []

    def set(self) -> None:
        self._marked = True
        for waiter in tuple(self._waiters):
            waiter.set()
        for scope in tuple(self._scopes):
            scope.cancel()

    def is_set(self) -> bool:
        return self._marked

    async def wait(self) -> None:
        if self._marked:
            return
        waiter = anyio.Event()
        self._waiters.append(waiter)
        try:
            if self._marked:
                return
            await waiter.wait()
        finally:
            self._waiters.remove(waiter)

    @contextmanager
    def ending(self) -> Iterator[anyio.CancelScope]:
        """A scope that this stop cancels, at once if it is already set."""

        with anyio.CancelScope() as scope:
            if self._marked:
                scope.cancel()
            self._scopes.append(scope)
            try:
                yield scope
            finally:
                self._scopes.remove(scope)


def provider_stop_bound() -> bool:
    """Whether this task has a host stop signal to wait on.

    ``provider_stop_marked`` is false both when nothing is bound and when a
    stop is bound but not yet marked. ``wait_for_provider_stop`` sleeps its
    whole argument when nothing is bound, so a caller that already has its
    own deadline must not use that sleep as a watch.
    """

    return _PROVIDER_STOP.get() is not None


def provider_stop_marked() -> bool:
    """Whether this task's host has already asked provider work to end."""

    stop = _PROVIDER_STOP.get()
    return stop is not None and stop.is_set()


@contextmanager
def bind_provider_stop(stop: ProviderStop) -> Iterator[None]:
    """Bind one host's stop signal for provider waits on this task.

    Child tasks inherit the binding. ``stop.set()`` is the host's own mark;
    it ends an in-flight idle wait and refuses another attempt. It is not a
    release policy, and a process-wide event would cross hosts that share a
    process.
    """

    token: Token[ProviderStop | None] = _PROVIDER_STOP.set(stop)
    try:
        yield
    finally:
        _PROVIDER_STOP.reset(token)


class HostIsStopping(Exception):
    """An account does not connect: the stop of this Host has begun."""

    def __init__(self) -> None:
        super().__init__("The account does not connect: the Host is stopping")


@contextmanager
def ends_with_provider_stop() -> Iterator[anyio.CancelScope]:
    """Cancel the body once this task's host asks provider work to end.

    ``cancel_called`` tells afterwards whether it did.
    """

    stop = _PROVIDER_STOP.get()
    with anyio.CancelScope() if stop is None else stop.ending() as scope:
        yield scope


async def wait_for_provider_stop(seconds: float) -> bool:
    """Sleep up to ``seconds``. Return whether a bound stop was marked.

    Unbound, this is one sleep and returns false. A stop that is already
    marked returns true without sleeping. A bound stop wakes this wait.
    """

    stop = _PROVIDER_STOP.get()
    if stop is None:
        await anyio.sleep(seconds)
        return False
    if stop.is_set():
        return True
    with anyio.move_on_after(seconds):
        await stop.wait()
    return stop.is_set()


class _StreamStopped(Exception):
    """The bound provider stop was marked while waiting for one chunk."""


class _ReadOutcome[T]:
    """What one ``__anext__`` produced, without entering the task group.

    A task group would report that error as an ``ExceptionGroup``. Callers
    that match ``TimeoutError`` or the transport type would then see a
    different category only while a host stop is bound.
    """

    def __init__(self) -> None:
        self.ended = False
        self.error: Exception | None = None
        self._items: list[T] = []

    def store(self, item: T) -> None:
        self._items.append(item)

    def has_item(self) -> bool:
        return bool(self._items)

    def item(self) -> T:
        return self._items[0]


async def _next_until_provider_stop[T](
    iterator: AsyncIterator[T],
    *,
    idle_budget: float,
    stop: ProviderStop,
) -> T:
    """One ``__anext__``, cancelled only when the idle budget or ``stop`` wins.

    Cancelling the read on a slice would resume the generator. The read task
    stays untouched until a chunk arrives, the stream ends, the upstream
    read fails, or this host's stop is marked.
    """

    if stop.is_set():
        raise _StreamStopped
    outcome: _ReadOutcome[T] = _ReadOutcome()

    async def _read(scope: anyio.CancelScope) -> None:
        try:
            outcome.store(await iterator.__anext__())
        except StopAsyncIteration:
            outcome.ended = True
        except Exception as error:
            outcome.error = error
        scope.cancel()

    async def _watch(scope: anyio.CancelScope) -> None:
        await stop.wait()
        scope.cancel()

    try:
        with anyio.fail_after(idle_budget):
            async with anyio.create_task_group() as group:
                group.start_soon(_read, group.cancel_scope)
                group.start_soon(_watch, group.cancel_scope)
    except TimeoutError:
        raise
    if outcome.ended:
        raise StopAsyncIteration
    if outcome.error is not None:
        raise outcome.error
    if outcome.has_item():
        return outcome.item()
    raise _StreamStopped


async def iterate_with_idle_guard[T](
    stream: AsyncIterator[T],
    *,
    deadline: LocalDeadline,
    stream_idle_timeout_seconds: float,
    model_name: str,
    provider: str,
) -> AsyncIterator[T]:
    """Yield ``stream``'s items one at a time, failing on a run of true silence.

    Obtains ``stream``'s own async iterator and awaits ``__anext__()``
    individually instead of consuming it with a bare ``async for``, bounding
    each await by ``min(stream_idle_timeout_seconds,
    deadline.remaining_seconds(now))``, recomputed immediately before every
    awaited item -- the lesser of the policy guardrail and the operation's
    remaining time, so this can never itself become a second total-duration
    authority. Receiving any item -- including one the caller treats as an
    empty/keep-alive chunk -- resets the window for the next item; only a run
    of true silence for the full idle budget trips it. ``StopAsyncIteration``
    ends the loop normally, exactly as a bare ``async for`` would.

    Unbound, each item is one uninterrupted wait of that lesser budget. A
    bound provider stop does not change that budget. Marking it ends the
    current wait and leaves the caller to refuse another attempt.
    """
    iterator = stream.__aiter__()
    stop = _PROVIDER_STOP.get()
    wait = ProviderStreamWait.FIRST_CHUNK
    while True:
        idle_budget = min(
            stream_idle_timeout_seconds,
            deadline.remaining_seconds(anyio.current_time()),
        )
        if stop is None:
            try:
                with anyio.fail_after(idle_budget):
                    item = await iterator.__anext__()
            except StopAsyncIteration:
                return
            except TimeoutError as exc:
                raise ProviderStreamIdleTimeout(
                    model=model_name,
                    provider=provider,
                    timeout_seconds=idle_budget,
                    wait=wait,
                ) from exc
            wait = ProviderStreamWait.NEXT_CHUNK
            yield item
            continue
        started = anyio.current_time()
        try:
            item = await _next_until_provider_stop(
                iterator, idle_budget=idle_budget, stop=stop
            )
        except StopAsyncIteration:
            return
        except _StreamStopped:
            raise ProviderStreamIdleTimeout(
                model=model_name,
                provider=provider,
                timeout_seconds=max(0.0, anyio.current_time() - started),
                wait=wait,
            ) from None
        except TimeoutError as exc:
            raise ProviderStreamIdleTimeout(
                model=model_name,
                provider=provider,
                timeout_seconds=idle_budget,
                wait=wait,
            ) from exc
        wait = ProviderStreamWait.NEXT_CHUNK
        yield item
