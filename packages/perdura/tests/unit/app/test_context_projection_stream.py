"""Native invalidations resume exact source logs and coalesce global hints."""

import asyncio

import anyio
import pytest
from helpers.context_stream_reads import ContextStreamReads
from helpers.held_loop_clock import held_loop_clock
from helpers.long_context_history import LONG_CONTEXT_ID
from helpers.long_context_reads import call_context
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.notice.message_name import MessageName
from perdura.app.channel_use_cases import ChannelUseCases
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.contracts.dashboard.projection import (
    DashboardProjectionEventKind,
    DashboardQueryFamily,
)
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    SchemaVersion,
)
from returns.result import Failure, Success


@pytest.mark.parametrize("overlap", ["buffered_context_hint", "keepalive_read"])
async def test_backend_invalidation_survives_coalescing_and_a_keepalive_read(
    monkeypatch, overlap
):
    runtime = ContextStreamReads()
    channels = ChannelUseCases(runtime)
    stream = (
        await channels.open_projection_stream(
            context_id=None, after_cursor=None, call_context=call_context()
        )
    ).unwrap()
    try:
        await anext(stream)
        if overlap == "buffered_context_hint":
            runtime.activity.publish(LogPosition(1)).unwrap()
            channels.invalidate_backend()
        else:
            original_read = runtime.snapshot_directory

            async def read_and_notify(call):
                directory = await original_read(call)
                channels.invalidate_backend()
                return directory

            monkeypatch.setattr(runtime, "snapshot_directory", read_and_notify)
        if overlap == "keepalive_read":
            with held_loop_clock() as clock:
                pending = asyncio.create_task(anext(stream))
                for _ in range(20):
                    await asyncio.sleep(0)
                clock.advance(60)
                event = await pending
        else:
            event = await anext(stream)
        events = [event]
        if DashboardQueryFamily.BACKEND not in event.families:
            events.append(await anext(stream))
        assert all(item.kind is DashboardProjectionEventKind.CHANGED for item in events)
        assert any(DashboardQueryFamily.BACKEND in item.families for item in events)
    finally:
        await stream.aclose()
        await runtime.close()


async def test_context_stream_starts_at_head_with_refresh_and_no_history_rebuild() -> (
    None
):
    runtime = ContextStreamReads()
    result = await ChannelUseCases(runtime).open_projection_stream(
        context_id=LONG_CONTEXT_ID, after_cursor=None, call_context=call_context()
    )
    assert isinstance(result, Success)
    stream = result.unwrap()
    try:
        first = await anext(stream)
        assert first.kind is DashboardProjectionEventKind.FULL_REFRESH
        assert first.context_id == LONG_CONTEXT_ID
        assert first.cursor == encode_message_log_cursor(
            runtime.fixture.state.log_position, context_id=LONG_CONTEXT_ID
        )
        assert first.families == tuple(DashboardQueryFamily)
        assert runtime.history_reads == []
    finally:
        await stream.aclose()
        await runtime.close()


async def test_context_reconnect_reads_only_after_its_exact_cursor() -> None:
    runtime = ContextStreamReads()
    message = next(iter(runtime.fixture.log.values()))
    runtime.messages = (
        (LogPosition(1), SchemaVersion(1), message),
        (LogPosition(2), SchemaVersion(1), message),
    )
    result = await ChannelUseCases(runtime).open_projection_stream(
        context_id=LONG_CONTEXT_ID,
        after_cursor=encode_message_log_cursor(
            LogPosition(1), context_id=LONG_CONTEXT_ID
        ),
        call_context=call_context(),
    )
    assert isinstance(result, Success)
    stream = result.unwrap()
    try:
        event = await anext(stream)
        assert event.kind is DashboardProjectionEventKind.CHANGED
        assert event.cursor == encode_message_log_cursor(
            LogPosition(2), context_id=LONG_CONTEXT_ID
        )
        assert runtime.history_reads == [LogPosition(1)]
    finally:
        await stream.aclose()
        await runtime.close()


@pytest.mark.parametrize("global_stream,foreign_cursor", ((True, False), (False, True)))
async def test_unrelated_cursor_cannot_be_reused(
    global_stream: bool, foreign_cursor: bool
) -> None:
    runtime = ContextStreamReads()
    try:
        result = await ChannelUseCases(runtime).open_projection_stream(
            context_id=None if global_stream else LONG_CONTEXT_ID,
            after_cursor=encode_message_log_cursor(
                LogPosition(1),
                context_id=ContextId("foreign") if foreign_cursor else LONG_CONTEXT_ID,
            ),
            call_context=call_context(),
        )
        assert isinstance(result, Failure)
    finally:
        await runtime.close()


async def test_global_consumers_receive_one_change_per_coalesced_advance() -> None:
    runtime = ContextStreamReads()
    channels = ChannelUseCases(runtime)
    first = (
        await channels.open_projection_stream(
            context_id=None, after_cursor=None, call_context=call_context()
        )
    ).unwrap()
    second = (
        await channels.open_projection_stream(
            context_id=None, after_cursor=None, call_context=call_context()
        )
    ).unwrap()
    try:
        for stream in (first, second):
            initial = await anext(stream)
            assert (initial.kind, initial.cursor) == (
                DashboardProjectionEventKind.FULL_REFRESH,
                None,
            )
        for position in range(1, 100):
            assert isinstance(runtime.activity.publish(LogPosition(position)), Success)
        for stream in (first, second):
            refreshed = await anext(stream)
            assert refreshed.kind is DashboardProjectionEventKind.CHANGED
            assert refreshed.cursor is None
        assert runtime.history_reads == []
        assert runtime.directory_reads == 4
    finally:
        await first.aclose()
        await second.aclose()
        await runtime.close()


async def test_authorization_is_rechecked_after_a_global_hint() -> None:
    runtime = ContextStreamReads()
    stream = (
        await ChannelUseCases(runtime).open_projection_stream(
            context_id=None, after_cursor=None, call_context=call_context()
        )
    ).unwrap()
    try:
        await anext(stream)
        runtime.denied = True
        runtime.activity.publish(LogPosition(1))
        with pytest.raises(ContextAccessDenied):
            await anext(stream)
    finally:
        await stream.aclose()
        await runtime.close()


async def test_global_changes_inside_one_window_reach_a_reader_as_one() -> None:
    runtime = ContextStreamReads()
    stream = (
        await ChannelUseCases(runtime).open_projection_stream(
            context_id=None, after_cursor=None, call_context=call_context()
        )
    ).unwrap()
    try:
        await anext(stream)
        runtime.activity.publish(LogPosition(1))
        first = await anext(stream)
        assert first.kind is DashboardProjectionEventKind.CHANGED
        for position in range(2, 50):
            runtime.activity.publish(LogPosition(position))
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            with held_loop_clock() as clock:
                pending = asyncio.create_task(anext(stream))
                await anyio.wait_all_tasks_blocked()
                assert not pending.done()
                clock.advance(1)
            following = await pending
        assert following.kind is DashboardProjectionEventKind.CHANGED
    finally:
        await stream.aclose()
        await runtime.close()


async def test_a_context_burst_reaches_a_reader_as_one_resumable_change() -> None:
    runtime = ContextStreamReads()
    message = next(iter(runtime.fixture.log.values()))
    runtime.messages = tuple(
        (LogPosition(position), SchemaVersion(1), message) for position in range(2, 40)
    )
    stream = (
        await ChannelUseCases(runtime).open_projection_stream(
            context_id=LONG_CONTEXT_ID,
            after_cursor=encode_message_log_cursor(
                LogPosition(1), context_id=LONG_CONTEXT_ID
            ),
            call_context=call_context(),
        )
    ).unwrap()
    try:
        burst = await anext(stream)
        assert burst.kind is DashboardProjectionEventKind.CHANGED
        assert burst.cursor == encode_message_log_cursor(
            LogPosition(39), context_id=LONG_CONTEXT_ID
        )
        runtime.messages = (
            *runtime.messages,
            (LogPosition(40), SchemaVersion(1), message),
        )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            with held_loop_clock() as clock:
                pending = asyncio.create_task(anext(stream))
                await anyio.wait_all_tasks_blocked()
                assert not pending.done()
                clock.advance(1)
            following = await pending
        assert following.cursor == encode_message_log_cursor(
            LogPosition(40), context_id=LONG_CONTEXT_ID
        )
        assert runtime.history_reads[-1] == LogPosition(39)
    finally:
        await stream.aclose()
        await runtime.close()


async def _global_stream(runtime: ContextStreamReads):
    stream = (
        await ChannelUseCases(runtime).open_projection_stream(
            context_id=None, after_cursor=None, call_context=call_context()
        )
    ).unwrap()
    assert (await anext(stream)).kind is DashboardProjectionEventKind.FULL_REFRESH
    return stream


async def test_a_global_change_names_the_context_that_advanced() -> None:
    runtime = ContextStreamReads()
    stream = await _global_stream(runtime)
    try:
        runtime.activity.publish_for_context(ContextId("context-a"), LogPosition(3))
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            event = await anext(stream)
        assert event.kind is DashboardProjectionEventKind.CHANGED
        assert event.context_id == ContextId("context-a")
        assert DashboardQueryFamily.BACKEND not in event.families
        assert event.families
    finally:
        await stream.aclose()
        await runtime.close()


async def test_advances_of_several_contexts_in_one_window_are_not_lost() -> None:
    runtime = ContextStreamReads()
    stream = await _global_stream(runtime)
    try:
        for name in ("context-a", "context-b", "context-a"):
            runtime.activity.publish_for_context(ContextId(name), LogPosition(2))
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            events = [await anext(stream), await anext(stream)]
        assert {event.context_id for event in events} == {
            ContextId("context-a"),
            ContextId("context-b"),
        }
    finally:
        await stream.aclose()
        await runtime.close()


async def test_a_host_change_names_no_context_and_only_the_backend_family() -> None:
    runtime = ContextStreamReads()
    channels = ChannelUseCases(runtime)
    stream = (
        await channels.open_projection_stream(
            context_id=None, after_cursor=None, call_context=call_context()
        )
    ).unwrap()
    try:
        await anext(stream)
        channels.invalidate_backend()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            event = await anext(stream)
        assert event.kind is DashboardProjectionEventKind.CHANGED
        assert event.context_id is None
        assert event.families == (DashboardQueryFamily.BACKEND,)
    finally:
        await stream.aclose()
        await runtime.close()


async def test_a_global_change_names_the_families_its_messages_can_change() -> None:
    runtime = ContextStreamReads()
    stream = await _global_stream(runtime)
    try:
        runtime.activity.publish_for_context(
            ContextId("context-a"),
            LogPosition(3),
            frozenset({MessageName("step.started"), MessageName("step.report")}),
        )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            event = await anext(stream)
        assert event.context_id == ContextId("context-a")
        assert DashboardQueryFamily.CODE_RUNS in event.families
        assert DashboardQueryFamily.PROGRESS in event.families
        assert DashboardQueryFamily.FILES not in event.families
        assert DashboardQueryFamily.CONVERSATION not in event.families
        assert DashboardQueryFamily.SETTINGS not in event.families
    finally:
        await stream.aclose()
        await runtime.close()


async def test_a_message_name_nobody_classified_changes_every_context_family() -> None:
    runtime = ContextStreamReads()
    stream = await _global_stream(runtime)
    try:
        runtime.activity.publish_for_context(
            ContextId("context-a"),
            LogPosition(3),
            frozenset({MessageName("step.started"), MessageName("future.unlisted")}),
        )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            event = await anext(stream)
        assert set(event.families) == set(DashboardQueryFamily) - {
            DashboardQueryFamily.BACKEND
        }
    finally:
        await stream.aclose()
        await runtime.close()


async def test_an_advance_without_names_stays_unclassified_beside_a_named_one() -> None:
    runtime = ContextStreamReads()
    stream = await _global_stream(runtime)
    try:
        context = ContextId("context-a")
        runtime.activity.publish_for_context(
            context, LogPosition(2), frozenset({MessageName("step.started")})
        )
        runtime.activity.publish_for_context(context, LogPosition(3))
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            event = await anext(stream)
        assert DashboardQueryFamily.SETTINGS in event.families
        assert DashboardQueryFamily.FILES in event.families
    finally:
        await stream.aclose()
        await runtime.close()
