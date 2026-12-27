"""The one way a use gets values out of the secret store.

A store may give a value only after a person did, so it is never asked on the
event loop. A use asks for its values where it needs them. A value it has not
read yet ends the attempt, whose holds are given back, a thread of its own asks
the store, and the attempt runs again from its first check. A value is kept
until its use ends.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Hashable
from concurrent.futures import Future
from contextlib import (
    AbstractAsyncContextManager,
    asynccontextmanager,
    nullcontext,
    suppress,
)
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from functools import partial
from threading import Thread
from time import monotonic
from typing import Final

from perdura.abi.execution.syscall_wait import tell_waits_for_others

type StoredValues = tuple[str, ...]

# How long a released synchronous read may hold the event loop of the Host.
_RELEASED_READ_SECONDS: Final = 3.0


@dataclass(frozen=True)
class _Stored:
    """One question to the store. Two that have the same name are the same."""

    name: Hashable
    read: Callable[[], StoredValues] = field(compare=False, repr=False)


@dataclass(frozen=True)
class _Use:
    """What one use has read, and the task whose attempt it can repeat."""

    answers: dict[_Stored, Future[StoredValues]] = field(
        default_factory=dict, repr=False
    )
    repeats: asyncio.Task[object] | None = None


_USE: ContextVar[_Use | None] = ContextVar("secret_use", default=None)


class _NotRead(BaseException):
    """Ends an attempt, also inside code of a Plugin that handles every error."""

    def __init__(self, asked: _Stored) -> None:
        super().__init__("The use needs a value that was not read yet")
        self.asked = asked


class SecretReadOnEventLoop(RuntimeError):
    """A read that would have stopped the whole Host was not made."""

    def __init__(self, asked: _Stored) -> None:
        super().__init__(
            "A secret value cannot be read on the event loop of the Host: the "
            "store may wait for a person. Read it in a worker thread."
        )
        self.asked = asked


class SecretStoreDidNotAnswer(TimeoutError):
    """A synchronous read on the event loop gave up, so that the Host goes on."""

    def __init__(self) -> None:
        super().__init__(
            f"The secret store did not answer within {_RELEASED_READ_SECONDS:g} "
            "seconds; it may wait for a person to unlock it. This read holds the "
            "event loop of the Host, so it waits no longer. Read the value in a "
            "worker thread, such as with asyncio.to_thread, which can wait."
        )


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def from_store(name: Hashable, read: Callable[[], StoredValues]) -> StoredValues:
    """What the store has under ``name``; ``read`` never runs on the event loop."""

    asked = _Stored(name, read)
    use = _USE.get()
    if use is not None and asked in use.answers:
        return use.answers[asked].result()
    if not _on_event_loop():
        return read()
    if use is not None and use.repeats is asyncio.current_task():
        raise _NotRead(asked)
    raise SecretReadOnEventLoop(asked)


def load_beside_the_loop(name: Hashable, load: Callable[[], object]) -> None:
    """Let a thread run ``load`` before an attempt on the event loop goes on.

    The attempt begins again, as for a value of the store, and meets here what
    ``load`` raised. Code that no attempt can repeat goes on at once and loads
    where it stands.
    """

    use = _USE.get()
    if use is None or use.repeats is None or not _on_event_loop():
        return
    if use.repeats is not asyncio.current_task():
        return

    def loaded() -> StoredValues:
        load()
        return ()

    asked = _Stored(name, loaded)
    if asked not in use.answers:
        raise _NotRead(asked)
    use.answers[asked].result()


def released_read[T](read: Callable[[], T]) -> T:
    """``read`` for a synchronous port that Plugins call on the event loop.

    That interface is released and answers at once, so a read outside a call of
    the Host waits here, but not longer than ``_RELEASED_READ_SECONDS``: the
    loop stands still meanwhile. A thread of its own asks the store.
    """

    outer = _USE.get() or _Use()
    use = _Use(answers=dict(outer.answers), repeats=outer.repeats)
    until = monotonic() + _RELEASED_READ_SECONDS
    while True:
        token = _USE.set(use)
        try:
            return read()
        except SecretReadOnEventLoop as refused:
            asked = refused.asked
        finally:
            _USE.reset(token)
        answered: Future[Future[StoredValues]] = Future()
        _in_its_own_thread(partial(_settle, answered, asked))
        try:
            use.answers[asked] = answered.result(max(0.0, until - monotonic()))
        except TimeoutError:
            raise SecretStoreDidNotAnswer from None


def _settle(answered: Future[Future[StoredValues]], asked: _Stored) -> None:
    answered.set_result(_answer(asked))


async def read_secrets[T](
    hold: Callable[[], AbstractAsyncContextManager[None]],
    attempt: Callable[[], Awaitable[T]],
) -> T:
    """Run ``attempt`` under ``hold`` and give the hold back while values are read.

    An attempt asks before its first effect, because it may start again there.
    An attempt inside another one belongs to that one, whose hold it may have.
    """

    task = asyncio.current_task()
    outer = _USE.get()
    if outer is not None and outer.repeats is task:
        async with hold():
            return await attempt()
    use = _Use(repeats=task)
    while True:
        token = _USE.set(use)
        try:
            async with hold():
                return await attempt()
        except _NotRead as missing:
            asked = missing.asked
        finally:
            _USE.reset(token)
        use.answers[asked] = await off_the_event_loop(partial(_answer, asked))


def _answer(asked: _Stored) -> Future[StoredValues]:
    """What the store said, a failure too: the attempt meets it where it asks."""

    answer: Future[StoredValues] = Future()
    try:
        answer.set_result(asked.read())
    except Exception as error:
        answer.set_exception(error)
    return answer


async def with_secrets[T](attempt: Callable[[], T]) -> T:
    """``read_secrets`` for a synchronous attempt that needs no hold."""

    async def attempted() -> T:
        return attempt()

    return await read_secrets(nullcontext, attempted)


@asynccontextmanager
async def secrets_at_hand(
    *reads: Callable[[], object],
) -> AsyncIterator[None]:
    """Give a body that cannot be repeated what these reads ask for."""

    use = _Use()

    def ask() -> None:
        for read in reads:
            # What a read raises, the body meets where it asks itself.
            with suppress(Exception):
                read()
        attempt = _USE.get()
        if attempt is not None:
            use.answers.update(attempt.answers)

    await with_secrets(ask)
    token = _USE.set(use)
    try:
        yield
    finally:
        _USE.reset(token)


def keeping_secrets[T](
    call: Callable[[], Awaitable[T]],
) -> Callable[[], Awaitable[T]]:
    """``call``, with what is at hand now. It asks nothing before ``call`` begins."""

    use = _USE.get()

    async def kept() -> T:
        token = _USE.set(use)
        try:
            return await call()
        finally:
            _USE.reset(token)

    return kept


async def off_the_event_loop[T](call: Callable[[], T]) -> T:
    """The answer of ``call`` from a thread that nothing has to wait for.

    The threads the Host shares are few, and its process ends only after them.
    """

    loop = asyncio.get_running_loop()
    answer: asyncio.Future[T] = loop.create_future()

    def settle(settled: Callable[[], None]) -> None:
        if not answer.done():
            settled()

    def run() -> None:
        try:
            settled = partial(answer.set_result, call())
        except BaseException as error:
            settled = partial(answer.set_exception, error)
        try:
            loop.call_soon_threadsafe(settle, settled)
        except RuntimeError:
            # The loop closed while the call went on: nobody asks any more.
            if not loop.is_closed():
                raise

    _in_its_own_thread(run)
    tell_waits_for_others()
    return await answer


def _in_its_own_thread(run: Callable[[], None]) -> None:
    Thread(
        target=copy_context().run, args=(run,), name="secret-store", daemon=True
    ).start()


__all__ = [
    "SecretReadOnEventLoop",
    "SecretStoreDidNotAnswer",
    "from_store",
    "keeping_secrets",
    "load_beside_the_loop",
    "off_the_event_loop",
    "read_secrets",
    "released_read",
    "secrets_at_hand",
    "with_secrets",
]
