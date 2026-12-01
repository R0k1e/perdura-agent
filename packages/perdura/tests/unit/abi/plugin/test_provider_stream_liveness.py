from __future__ import annotations

from collections.abc import AsyncIterator

import anyio
import anyio.lowlevel
import pytest
from helpers.held_loop_clock import held_loop_clock, settle_without_elapsed_time
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.provider_stream_liveness import (
    ProviderStop,
    ProviderStreamIdleTimeout,
    bind_provider_stop,
    iterate_with_idle_guard,
    wait_for_provider_stop,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.response_shape import provider_error_from_exception


async def _stream(
    items: list[object], *, delay_seconds: float = 0.0
) -> AsyncIterator[object]:
    for item in items:
        if delay_seconds:
            await anyio.sleep(delay_seconds)
        yield item


async def _silent_stream() -> AsyncIterator[object]:
    await anyio.sleep_forever()
    yield "unreachable"  # pragma: no cover


@pytest.mark.asyncio
async def test_iterate_with_idle_guard_yields_every_item_and_ends_normally() -> None:
    deadline = create_local_deadline(60.0)

    received = [
        item
        async for item in iterate_with_idle_guard(
            _stream(["a", "b", "c"]),
            deadline=deadline,
            stream_idle_timeout_seconds=5.0,
            model_name="model-x",
            provider="provider-x",
        )
    ]

    assert received == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_iterate_with_idle_guard_tolerates_gaps_under_the_idle_budget() -> None:
    """Each item resets the idle window; a run of small gaps never trips it."""
    deadline = create_local_deadline(60.0)

    received = [
        item
        async for item in iterate_with_idle_guard(
            _stream(["a", "b", "c"], delay_seconds=0.02),
            deadline=deadline,
            stream_idle_timeout_seconds=1.0,
            model_name="model-x",
            provider="provider-x",
        )
    ]

    assert received == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_iterate_with_idle_guard_raises_on_a_run_of_true_silence() -> None:
    deadline = create_local_deadline(60.0)

    with pytest.raises(ProviderStreamIdleTimeout) as exc_info:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async for _ in iterate_with_idle_guard(
                _silent_stream(),
                deadline=deadline,
                stream_idle_timeout_seconds=0.05,
                model_name="model-x",
                provider="provider-x",
            ):
                pass

    context = exc_info.value.context
    assert context["timeout_owner"] == "transport"
    assert context["transport_phase"] == "idle"
    assert context["model"] == "model-x"
    assert context["provider"] == "provider-x"
    timeout_seconds = context["timeout_seconds"]
    assert isinstance(timeout_seconds, float)
    assert 0.0 < timeout_seconds <= 0.05


@pytest.mark.asyncio
async def test_iterate_with_idle_guard_is_bounded_by_the_lesser_of_guardrail_and_remaining_deadline() -> (
    None
):
    """STALLED-INFER-003's rule: `min(stream_idle_timeout_seconds, remaining)`.

    A generous `stream_idle_timeout_seconds` (10s) must not delay failure
    past a much shorter remaining deadline (~0.05s) -- the guard can never
    itself become a second total-duration authority above the deadline.
    """
    deadline = create_local_deadline(0.05)

    with pytest.raises(ProviderStreamIdleTimeout) as exc_info:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async for _ in iterate_with_idle_guard(
                _silent_stream(),
                deadline=deadline,
                stream_idle_timeout_seconds=10.0,
                model_name="model-x",
                provider="provider-x",
            ):
                pass

    timeout_seconds = exc_info.value.context["timeout_seconds"]
    assert isinstance(timeout_seconds, float)
    assert timeout_seconds <= 0.05


@pytest.mark.asyncio
async def test_iterate_with_idle_guard_on_an_idle_only_deadline_uses_the_idle_budget() -> (
    None
):
    """A streaming decision has no total wall clock, so remaining does not
    shrink the idle window to zero after decision_phase_timeout_seconds.
    """
    received = [
        item
        async for item in iterate_with_idle_guard(
            _stream(["a", "b"], delay_seconds=0.02),
            deadline=LocalDeadline.idle_only(),
            stream_idle_timeout_seconds=1.0,
            model_name="model-x",
            provider="provider-x",
        )
    ]

    assert received == ["a", "b"]


@pytest.mark.asyncio
async def test_a_bound_provider_stop_still_yields_every_chunk() -> None:
    stop = ProviderStop()
    deadline = create_local_deadline(60.0)

    with bind_provider_stop(stop):
        received = [
            item
            async for item in iterate_with_idle_guard(
                _stream(["a", "b", "c"], delay_seconds=0.02),
                deadline=deadline,
                stream_idle_timeout_seconds=5.0,
                model_name="model-x",
                provider="provider-x",
            )
        ]

    assert received == ["a", "b", "c"]
    assert not stop.is_set()


@pytest.mark.asyncio
async def test_a_bound_unmarked_stop_keeps_the_idle_budget() -> None:
    stop = ProviderStop()
    deadline = create_local_deadline(60.0)

    with (
        bind_provider_stop(stop),
        pytest.raises(ProviderStreamIdleTimeout) as exc_info,
        anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS),
    ):
        async for _ in iterate_with_idle_guard(
            _silent_stream(),
            deadline=deadline,
            stream_idle_timeout_seconds=0.05,
            model_name="model-x",
            provider="provider-x",
        ):
            pass

    timeout_seconds = exc_info.value.context["timeout_seconds"]
    assert isinstance(timeout_seconds, float)
    assert 0.0 < timeout_seconds <= 0.05


@pytest.mark.asyncio
async def test_a_marked_provider_stop_ends_silence_before_the_idle_budget() -> None:
    """A host stop marked during the wait must not sit out the idle budget.

    The loop clock is held, so neither the idle budget nor a poll can come
    due: only the mark itself can end the silent read.
    """

    idle_budget_seconds = 30.0
    stop = ProviderStop()
    started = anyio.Event()

    async def _silent_after_start() -> AsyncIterator[object]:
        started.set()
        await anyio.sleep_forever()
        yield "unreachable"  # pragma: no cover

    async def _mark_once_waiting() -> None:
        # `started` is set by the read itself, which then suspends in silence.
        await started.wait()
        stop.set()

    async def _read_until_stopped() -> ProviderStreamIdleTimeout | None:
        async with anyio.create_task_group() as group:
            group.start_soon(_mark_once_waiting)
            try:
                with bind_provider_stop(stop):
                    async for _ in iterate_with_idle_guard(
                        _silent_after_start(),
                        deadline=LocalDeadline.idle_only(),
                        stream_idle_timeout_seconds=idle_budget_seconds,
                        model_name="model-x",
                        provider="provider-x",
                    ):
                        pass
            except ProviderStreamIdleTimeout as stopped:
                return stopped
        return None

    stopped = await settle_without_elapsed_time(_read_until_stopped())

    assert stopped is not None
    timeout_seconds = stopped.context["timeout_seconds"]
    assert isinstance(timeout_seconds, float)
    assert 0.0 <= timeout_seconds < idle_budget_seconds


class _RaisingStream:
    """An async iterator whose next item is one real upstream failure."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    def __aiter__(self) -> _RaisingStream:
        return self

    async def __anext__(self) -> object:
        raise self._error


class UpstreamAuthenticationError(Exception):
    """A non-timeout transport failure whose name selects its own category."""


async def _consume(stream: AsyncIterator[object], *, bound: bool) -> None:
    stop = ProviderStop()

    async def _read() -> None:
        async for _ in iterate_with_idle_guard(
            stream,
            deadline=create_local_deadline(60.0),
            stream_idle_timeout_seconds=5.0,
            model_name="model-x",
            provider="provider-x",
        ):
            pass

    if bound:
        with bind_provider_stop(stop):
            await _read()
        return
    await _read()


async def _raised(error: Exception, *, bound: bool) -> BaseException:
    try:
        await _consume(_RaisingStream(error), bound=bound)
    except BaseException as caught:
        return caught
    raise AssertionError("upstream iterator returned without its error")


def _classified(error: Exception) -> tuple[object, object, str]:
    mapped = provider_error_from_exception(
        error if isinstance(error, Exception) else RuntimeError(str(error)),
        model="model-x",
        provider="provider-x",
        location="test_provider_stream_liveness",
    )
    return mapped.category, mapped.code, mapped.context["error_type"]


@pytest.mark.asyncio
async def test_a_bound_read_keeps_an_upstream_timeout_category() -> None:
    """Host binding must not wrap the iterator's TimeoutError in a group."""

    unbound_error = TimeoutError("upstream read timed out")
    bound_error = TimeoutError("upstream read timed out")
    unbound = await _raised(unbound_error, bound=False)
    bound = await _raised(bound_error, bound=True)

    assert isinstance(unbound, ProviderStreamIdleTimeout)
    assert unbound.__cause__ is unbound_error
    assert type(bound) is type(unbound)
    assert isinstance(bound, ProviderStreamIdleTimeout)
    assert bound.__cause__ is bound_error
    assert _classified(bound) == _classified(unbound)
    assert _classified(bound)[2] == "ProviderStreamIdleTimeout"


@pytest.mark.asyncio
async def test_a_bound_read_keeps_a_non_timeout_upstream_error() -> None:
    """A transport failure stays that object, bound or not."""

    unbound_error = UpstreamAuthenticationError("token rejected")
    bound_error = UpstreamAuthenticationError("token rejected")
    unbound = await _raised(unbound_error, bound=False)
    bound = await _raised(bound_error, bound=True)

    assert unbound is unbound_error
    assert bound is bound_error
    assert _classified(bound) == _classified(unbound)
    assert _classified(bound)[2] == "UpstreamAuthenticationError"


@pytest.mark.asyncio
async def test_another_hosts_stop_does_not_end_this_wait() -> None:
    mine = ProviderStop()
    other = ProviderStop()
    other.set()
    with held_loop_clock() as clock, bind_provider_stop(mine):
        async with anyio.create_task_group() as group:
            stopped: list[bool] = []

            async def wait() -> None:
                stopped.append(await wait_for_provider_stop(1.0))

            group.start_soon(wait)
            await anyio.wait_all_tasks_blocked()
            assert stopped == []
            clock.advance(2.0)
    assert stopped == [False]
    assert not mine.is_set()


@pytest.mark.asyncio
async def test_a_marked_stop_wakes_the_wait_without_a_poll_interval() -> None:
    """The host signal itself wakes the waiter while it is already blocked.

    The mark lands on a held loop clock, where no timer -- a poll interval or
    the wait's own bound -- can come due before the waiter returns.
    """

    stop = ProviderStop()
    entered = anyio.Event()
    result: list[bool] = []

    async def _wait() -> None:
        with bind_provider_stop(stop):
            entered.set()
            result.append(await wait_for_provider_stop(5.0))

    async def _mark_the_blocked_wait() -> None:
        async with anyio.create_task_group() as group:
            group.start_soon(_wait)
            # The waiter runs from `entered.set()` into its wait without a
            # checkpoint, so it is blocked once this task resumes.
            await entered.wait()
            await anyio.lowlevel.checkpoint()
            assert result == []
            stop.set()

    await settle_without_elapsed_time(_mark_the_blocked_wait())

    assert result == [True]


@pytest.mark.asyncio
async def test_provider_stream_idle_timeout_is_a_timeout_error() -> None:
    """Classified `ProviderErrorCategory.TRANSPORT`/`ProviderErrorCode.TIMEOUT` by
    every adapter's existing `except (TimeoutError, ...)` handling with no
    further change there -- see `test_codex_subscription.py`'s and
    `test_claude_code_subscription.py`'s own idle-stall coverage for the
    end-to-end proof through each provider adapter.
    """
    assert issubclass(ProviderStreamIdleTimeout, TimeoutError)
