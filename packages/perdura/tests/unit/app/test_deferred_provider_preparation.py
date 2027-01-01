"""An acquired provider serves warm requests without another worker dispatch."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from perdura.abi.plugin.declarations import PluginKernelRegistrarDocument
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.provider import ModelCompletion, UsageMetrics
from perdura.abi.tool.handle_status import SessionState
from perdura.app.plugin_host import deferred_bindings
from perdura.app.plugin_host.deferred_bindings import (
    DeferredLLMService,
    DeferredResourceRegistrar,
    DeferredRuntime,
)
from perdura.app.secret_reads import from_store
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import ContextId
from returns.result import Success


class _Provider:
    def __init__(self) -> None:
        self.deadlines: list[object] = []

    async def complete(self, messages, **kwargs):
        self.deadlines.append(kwargs["deadline"])
        return Success(
            ModelCompletion(content="ready", finish_reason="stop", usage=UsageMetrics())
        )


@pytest.mark.anyio
async def test_an_acquired_provider_needs_no_more_worker_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _Provider()
    service = DeferredLLMService(lambda: provider, secret_reads=tuple)
    await service.prepare()

    async def forbidden(*args, **kwargs):
        raise AssertionError("an acquired provider scheduled another worker")

    monkeypatch.setattr(deferred_bindings, "off_the_event_loop", forbidden)
    deadline = create_local_deadline(30.0)
    for _ in range(2):
        await service.prepare()
        result = await service.complete(
            [{"role": "user", "content": "hi"}],
            deadline=deadline,
            stream_idle_timeout_seconds=30.0,
            model_name="prepared",
        )
        assert result.unwrap().content == "ready"
    assert provider.deadlines == [deadline, deadline]
    assert all(observed is deadline for observed in provider.deadlines)


@pytest.mark.anyio
async def test_failed_provider_preparation_can_be_retried() -> None:
    provider = _Provider()
    attempts = 0

    def create():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ValueError("first preparation failed")
        return provider

    service = DeferredLLMService(create, secret_reads=tuple)
    with pytest.raises(ValueError, match="first preparation failed"):
        await service.prepare()
    await service.prepare()
    await service.prepare()
    assert attempts == 2


def test_a_replaced_cold_runtime_reports_old_sessions_closed_without_loading() -> None:
    class ColdRuntime:
        acquired = None

        def get(self):
            raise AssertionError("A session-state read acquired a new runtime")

    registrar = DeferredResourceRegistrar(
        PluginKernelRegistrarDocument(
            factory=PluginCallableReference(module="runtime", attribute="create"),
            held_handle_types=frozenset({"MCPHandle"}),
            resource_type="mcp",
        ),
        ColdRuntime(),  # type: ignore[arg-type] -- exercise the public cold-runtime seam.
    )
    identity = {"server_name": "example", "session_id": "old-session"}
    assert not registrar.holds(identity, context_id=ContextId("owner"))
    assert (
        registrar.recorded_end(identity, context_id=ContextId("owner"))
        is SessionState.CLOSED
    )
    assert registrar.acquired_registrar is None


def _runtime(
    create: Callable[[], object], *reads: Callable[[], object]
) -> DeferredRuntime[object]:
    """A runtime object that ``create`` makes, as the Host gives it to a call."""

    return DeferredRuntime(
        SimpleNamespace(),  # type: ignore[arg-type] -- only the resolver reads it.
        PluginCallableReference(module="runtime", attribute="create"),
        SimpleNamespace(secret_reads=lambda: reads),  # type: ignore[arg-type]
        object,
        lambda _package, _reference: lambda _context: create(),
    )


# How long a loop that stands still is left so before the test says it did.
_STANDS_STILL_SECONDS = 30.0


class _HeldCreation:
    """A creation in another thread that ends once the event loop goes on."""

    def __init__(self) -> None:
        self.begun = Event()
        self.loop_went_on: bool | None = None
        self._ends = Event()

    def create(self) -> str:
        self.begun.set()
        self.loop_went_on = self._ends.wait(_STANDS_STILL_SECONDS)
        return "from the thread"

    async def let_end(self) -> None:
        while not self.begun.is_set():
            await asyncio.sleep(0)
        # The call has gone on to where it needs the runtime object.
        for _turn in range(20):
            await asyncio.sleep(0.001)
        self._ends.set()


@pytest.mark.anyio
async def test_a_call_joins_a_second_attempt_without_holding_the_loop() -> None:
    first, fail = Event(), Event()
    second = _HeldCreation()
    attempts = 0

    def create() -> object:
        nonlocal attempts
        attempts += 1
        if attempts > 1:
            return second.create()
        first.set()
        fail.wait()
        raise ValueError("first attempt failed")

    runtime = _runtime(create)

    def failing() -> None:
        with pytest.raises(ValueError, match="first attempt failed"):
            runtime.get()

    earlier, later = Thread(target=failing), Thread(target=runtime.get)
    earlier.start()
    first.wait()

    async def used() -> object:
        async with runtime.entered() as value:
            return value

    call = asyncio.create_task(used())
    await asyncio.sleep(0)

    # One turn of the loop, in which the first attempt fails and another begins.
    fail.set()
    earlier.join()
    later.start()
    second.begun.wait()

    await second.let_end()
    assert await call == "from the thread"
    later.join()
    assert second.loop_went_on
    assert attempts == 2


@pytest.mark.anyio
async def test_a_call_that_reads_a_secret_joins_an_attempt_begun_meanwhile() -> None:
    other = _HeldCreation()
    attempts = 0

    def read() -> tuple[str, ...]:
        # The store answers the call only after another thread began an attempt.
        thread.start()
        other.begun.wait()
        return ("a-value",)

    def create() -> object:
        nonlocal attempts
        attempts += 1
        if attempts > 1:
            return other.create()
        return from_store("a-name", read)

    runtime = _runtime(create)
    thread = Thread(target=runtime.get)

    async def used() -> object:
        async with runtime.entered() as value:
            return value

    call = asyncio.create_task(used())
    await other.let_end()
    assert await call == "from the thread"
    thread.join()
    assert other.loop_went_on
    assert attempts == 2


@pytest.mark.anyio
async def test_a_thread_does_not_get_the_repetition_of_a_call() -> None:
    """The call begins its attempt again; a thread that joined it does so too."""

    got: list[object] = []

    def join() -> None:
        try:
            got.append(runtime.get())
        except BaseException as error:
            got.append(error)

    thread = Thread(target=join)
    attempts = 0

    def create() -> object:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            thread.start()
            # The thread waits for this attempt; one that is late makes its own.
            thread.join(0.2)
        return from_store("a-name", lambda: ("a-value",))

    runtime = _runtime(create)
    async with runtime.entered() as value:
        assert value == ("a-value",)
    await asyncio.to_thread(thread.join)
    assert got == [("a-value",)]
