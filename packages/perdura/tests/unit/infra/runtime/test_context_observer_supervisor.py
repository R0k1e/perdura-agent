"""Behavior contract for per-Context schedule and delivery runtime services."""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import Mock

import anyio
import pytest
from anyio.abc import TaskGroup
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.runtime.context_observer_supervisor import (
    OBSERVER_RESTART_POLICY,
    ContextObserverSupervisor,
    ConversationRunNaming,
    ObserverQuarantine,
    ObserverRestartPolicy,
)
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.primitive.identities import ContextId, LogPosition, OccurredAt


class _Subscription:
    def __init__(self, context_id: ContextId, close_order: list[ContextId]) -> None:
        sender, receiver = anyio.create_memory_object_stream[LogPosition](1)
        self._sender: MemoryObjectSendStream[LogPosition] = sender
        self._receiver: MemoryObjectReceiveStream[LogPosition] = receiver
        self.close_count = 0
        self._context_id = context_id
        self._close_order = close_order

    async def receive(self) -> LogPosition:
        return await self._receiver.receive()

    async def aclose(self) -> None:
        if self.close_count > 0:
            return
        self.close_count += 1
        self._close_order.append(self._context_id)
        await self._sender.aclose()
        await self._receiver.aclose()

    async def publish(self, position: LogPosition) -> None:
        await self._sender.send(position)


class _SubscriptionFactory:
    def __init__(self) -> None:
        self.calls: list[ContextId] = []
        self.subscriptions: dict[ContextId, _Subscription] = {}
        self.close_order: list[ContextId] = []

    def __call__(self, context_id: ContextId) -> _Subscription:
        self.calls.append(context_id)
        subscription = _Subscription(context_id, self.close_order)
        self.subscriptions[context_id] = subscription
        return subscription


class _ScheduleReconciler:
    def __init__(self) -> None:
        self.calls: list[ContextId] = []

    async def reconcile(self, context_id: ContextId) -> OccurredAt | None:
        self.calls.append(context_id)
        return None


class _DeliveryCatchUp:
    def __init__(self) -> None:
        self.calls: list[ContextId] = []

    async def catch_up(self, context_id: ContextId) -> None:
        self.calls.append(context_id)


class _OperationRecovery(_DeliveryCatchUp):
    pass


class _SourceBindings:
    def __init__(self, *, block_stop: bool = False) -> None:
        self.stop_started = anyio.Event()
        self.release_stop = anyio.Event()
        if not block_stop:
            self.release_stop.set()
        self.stop_calls: list[ContextId] = []
        self.reconcile_calls: list[ContextId] = []

    async def start(self, context_id: ContextId, task_group: TaskGroup) -> None:
        del context_id, task_group

    async def reconcile(self, context_id: ContextId) -> None:
        self.reconcile_calls.append(context_id)

    async def stop(self, context_id: ContextId) -> None:
        self.stop_calls.append(context_id)
        self.stop_started.set()
        await self.release_stop.wait()

    async def close(self) -> None:
        return None


class _Naming:
    async def name_new_runs(self, context_id: ContextId, task_group: object) -> None:
        del context_id, task_group

    def in_flight(self, context_id: ContextId) -> bool:
        del context_id
        return False


class _Conversations:
    def __init__(self) -> None:
        self.calls: list[ContextId] = []

    async def dispatch_pending_context_conversation(
        self, context_id: ContextId
    ) -> None:
        self.calls.append(context_id)


class _Clock:
    async def wait_until(self, due_at: OccurredAt) -> None:
        raise AssertionError(f"unexpected deadline: {due_at!r}")


def _manager(
    factory: _SubscriptionFactory,
    schedules: _ScheduleReconciler,
    deliveries: _DeliveryCatchUp,
    source_bindings: _SourceBindings | None = None,
    naming: ConversationRunNaming | None = None,
) -> ContextObserverSupervisor:
    return ContextObserverSupervisor(
        diagnostics=Mock(),
        cleanup_timeout_seconds=1,
        restart_policy=OBSERVER_RESTART_POLICY,
        quarantine=ObserverQuarantine(),
        subscription_factory=factory,
        schedule_reconciler=schedules,
        delivery_catch_up=deliveries,
        schedule_clock=_Clock(),
        operation_recovery=_OperationRecovery(),
        source_bindings=_SourceBindings()
        if source_bindings is None
        else source_bindings,
        conversations=_Conversations(),
        naming=_Naming() if naming is None else naming,
    )


async def _wait_for_count(values: list[ContextId], expected: int) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while len(values) < expected:
            await anyio.sleep(0)


@pytest.mark.anyio
async def test_start_catches_up_then_one_subscription_fans_out_each_advance() -> None:
    factory = _SubscriptionFactory()
    schedules = _ScheduleReconciler()
    deliveries = _DeliveryCatchUp()
    context_id = ContextId("context-1")
    manager = _manager(factory, schedules, deliveries)

    async with manager:
        await manager.start(context_id)

        assert manager.is_running(context_id)

        schedule_count = len(schedules.calls)
        await factory.subscriptions[context_id].publish(LogPosition(7))
        await _wait_for_count(schedules.calls, schedule_count + 1)
        await _wait_for_count(deliveries.calls, 2)

    assert schedules.calls[-1] == context_id
    assert factory.subscriptions[context_id].close_count == 1


class _HangingNaming:
    """A naming inference that never answers."""

    def __init__(self) -> None:
        self.cancelled = anyio.Event()

    async def name_new_runs(self, context_id: ContextId, task_group: TaskGroup) -> None:
        del context_id
        task_group.start_soon(self._never_answers)

    def in_flight(self, context_id: ContextId) -> bool:
        del context_id
        return False

    async def _never_answers(self) -> None:
        try:
            await anyio.sleep_forever()
        finally:
            self.cancelled.set()


@pytest.mark.anyio
async def test_closing_cancels_a_naming_that_never_answers() -> None:
    naming = _HangingNaming()
    manager = _manager(
        _SubscriptionFactory(), _ScheduleReconciler(), _DeliveryCatchUp(), naming=naming
    )

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with manager:
            await manager.start(ContextId("context-1"))

    assert naming.cancelled.is_set()


@pytest.mark.anyio
async def test_duplicate_start_rejects_without_second_subscription() -> None:
    factory = _SubscriptionFactory()
    manager = _manager(factory, _ScheduleReconciler(), _DeliveryCatchUp())
    context_id = ContextId("context-1")

    async with manager:
        await manager.start(context_id)
        with pytest.raises(RuntimeError, match="already running"):
            await manager.start(context_id)


@pytest.mark.anyio
async def test_stop_is_idempotent_and_closes_context_subscription() -> None:
    factory = _SubscriptionFactory()
    manager = _manager(factory, _ScheduleReconciler(), _DeliveryCatchUp())
    context_id = ContextId("context-1")

    async with manager:
        await manager.start(context_id)
        await manager.stop(context_id)
        await manager.stop(context_id)

        assert not manager.is_running(context_id)
    assert factory.subscriptions[context_id].close_count == 1


@pytest.mark.anyio
async def test_stop_keeps_context_registered_until_source_bindings_close() -> None:
    factory = _SubscriptionFactory()
    source_bindings = _SourceBindings(block_stop=True)
    manager = _manager(
        factory,
        _ScheduleReconciler(),
        _DeliveryCatchUp(),
        source_bindings,
    )
    context_id = ContextId("context-1")

    async with manager:
        await manager.start(context_id)
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(manager.stop, context_id)
            await source_bindings.stop_started.wait()

            assert manager.is_running(context_id)
            with pytest.raises(RuntimeError, match="already running"):
                await manager.start(context_id)

            source_bindings.release_stop.set()

        assert not manager.is_running(context_id)
        assert source_bindings.stop_calls == [context_id]


@pytest.mark.anyio
async def test_close_stops_every_context_and_rejects_later_start() -> None:
    factory = _SubscriptionFactory()
    manager = _manager(factory, _ScheduleReconciler(), _DeliveryCatchUp())
    first = ContextId("context-1")
    second = ContextId("context-2")

    async with manager:
        await manager.start(first)
        await manager.start(second)
        await manager.close()
        await manager.close()

        assert not manager.is_running(first)
        assert not manager.is_running(second)
        with pytest.raises(RuntimeError, match="open async context"):
            await manager.start(ContextId("context-3"))

    assert factory.subscriptions[first].close_count == 1
    assert factory.subscriptions[second].close_count == 1
    assert factory.close_order == [second, first]


@pytest.mark.anyio
async def test_startup_failure_closes_subscription_without_running_context() -> None:
    class _FailingDelivery:
        async def catch_up(self, context_id: ContextId) -> None:
            raise ValueError(f"catch-up failed for {context_id}")

    factory = _SubscriptionFactory()
    manager = ContextObserverSupervisor(
        diagnostics=Mock(),
        cleanup_timeout_seconds=1,
        restart_policy=OBSERVER_RESTART_POLICY,
        quarantine=ObserverQuarantine(),
        subscription_factory=factory,
        schedule_reconciler=_ScheduleReconciler(),
        delivery_catch_up=_FailingDelivery(),
        schedule_clock=_Clock(),
        operation_recovery=_OperationRecovery(),
        source_bindings=_SourceBindings(),
        conversations=_Conversations(),
        naming=_Naming(),
    )
    context_id = ContextId("context-1")

    async with manager:
        with pytest.raises(ValueError, match="catch-up failed"):
            await manager.start(context_id)

        assert not manager.is_running(context_id)

    assert factory.subscriptions[context_id].close_count == 1


@pytest.mark.anyio
async def test_outer_cancellation_preserves_raii_and_cancel_scope_stack() -> None:
    factory = _SubscriptionFactory()
    manager = _manager(factory, _ScheduleReconciler(), _DeliveryCatchUp())
    context_id = ContextId("context-1")

    with anyio.CancelScope() as outer_scope:
        async with manager:
            await manager.start(context_id)
            outer_scope.cancel()
            await anyio.sleep(0)

    assert outer_scope.cancelled_caught
    assert factory.subscriptions[context_id].close_count == 1
    assert not manager.is_running(context_id)


@pytest.mark.anyio
async def test_real_log_hub_drives_pending_conversations_after_startup_and_restart() -> (
    None
):
    context_id = ContextId("context-conversation")
    hub = LogAdvanceHub(location="test.context-observers")
    conversations = _Conversations()
    recovery = _OperationRecovery()
    sources = _SourceBindings()
    subscriptions: list[ContextId] = []

    def subscribe(owner: ContextId):
        assert owner == context_id
        subscriptions.append(owner)
        return hub.subscribe()

    def manager() -> ContextObserverSupervisor:
        return ContextObserverSupervisor(
            diagnostics=Mock(),
            cleanup_timeout_seconds=1,
            restart_policy=OBSERVER_RESTART_POLICY,
            quarantine=ObserverQuarantine(),
            subscription_factory=subscribe,
            schedule_reconciler=_ScheduleReconciler(),
            delivery_catch_up=_DeliveryCatchUp(),
            schedule_clock=_Clock(),
            operation_recovery=recovery,
            source_bindings=sources,
            conversations=conversations,
            naming=_Naming(),
        )

    async with manager() as first:
        await first.start(context_id)
        hub.publish(LogPosition(11))
        await _wait_for_count(conversations.calls, 2)
    # No notification survives shutdown. Restart still reads pending work.
    async with manager() as second:
        await second.start(context_id)
    assert subscriptions == [context_id, context_id]
    await hub.aclose()


@pytest.mark.anyio
async def test_pending_conversation_startup_failure_releases_subscription_for_retry() -> (
    None
):
    class _FailOnce(_Conversations):
        async def dispatch_pending_context_conversation(
            self, context_id: ContextId
        ) -> None:
            await super().dispatch_pending_context_conversation(context_id)
            if len(self.calls) == 1:
                raise ValueError("conversation admission unavailable")

    factory = _SubscriptionFactory()
    conversations = _FailOnce()
    manager = ContextObserverSupervisor(
        diagnostics=Mock(),
        cleanup_timeout_seconds=1,
        restart_policy=OBSERVER_RESTART_POLICY,
        quarantine=ObserverQuarantine(),
        subscription_factory=factory,
        schedule_reconciler=_ScheduleReconciler(),
        delivery_catch_up=_DeliveryCatchUp(),
        schedule_clock=_Clock(),
        operation_recovery=_OperationRecovery(),
        source_bindings=_SourceBindings(),
        conversations=conversations,
        naming=_Naming(),
    )
    context_id = ContextId("context-retry")
    async with manager:
        with pytest.raises(ValueError, match="admission unavailable"):
            await manager.start(context_id)
        assert not manager.is_running(context_id)
        assert factory.subscriptions[context_id].close_count == 1
        await manager.start(context_id)
        assert manager.is_running(context_id)


@pytest.mark.anyio
async def test_concurrent_start_during_recovery_does_not_duplicate_subscription() -> (
    None
):
    class _BlockedRecovery(_OperationRecovery):
        def __init__(self) -> None:
            super().__init__()
            self.entered = anyio.Event()
            self.release = anyio.Event()

        async def catch_up(self, context_id: ContextId) -> None:
            await super().catch_up(context_id)
            self.entered.set()
            await self.release.wait()

    factory = _SubscriptionFactory()
    recovery = _BlockedRecovery()
    manager = ContextObserverSupervisor(
        diagnostics=Mock(),
        cleanup_timeout_seconds=1,
        restart_policy=OBSERVER_RESTART_POLICY,
        quarantine=ObserverQuarantine(),
        subscription_factory=factory,
        schedule_reconciler=_ScheduleReconciler(),
        delivery_catch_up=_DeliveryCatchUp(),
        schedule_clock=_Clock(),
        operation_recovery=recovery,
        source_bindings=_SourceBindings(),
        conversations=_Conversations(),
        naming=_Naming(),
    )
    context_id = ContextId("context-starting")
    async with manager:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(manager.start, context_id)
            await recovery.entered.wait()
            with pytest.raises(RuntimeError, match="already running"):
                await manager.start(context_id)
            recovery.release.set()
    assert factory.subscriptions[context_id].close_count == 1


@pytest.mark.anyio
async def test_cancellation_during_startup_shields_release_and_allows_retry() -> None:
    class _BlockedRecovery(_OperationRecovery):
        def __init__(self) -> None:
            super().__init__()
            self.entered = anyio.Event()
            self.block = True

        async def catch_up(self, context_id: ContextId) -> None:
            await super().catch_up(context_id)
            if self.block:
                self.entered.set()
                await anyio.sleep_forever()

    recovery = _BlockedRecovery()
    factory = _SubscriptionFactory()
    sources = _SourceBindings()
    manager = ContextObserverSupervisor(
        diagnostics=Mock(),
        cleanup_timeout_seconds=1,
        restart_policy=OBSERVER_RESTART_POLICY,
        quarantine=ObserverQuarantine(),
        subscription_factory=factory,
        schedule_reconciler=_ScheduleReconciler(),
        delivery_catch_up=_DeliveryCatchUp(),
        schedule_clock=_Clock(),
        operation_recovery=recovery,
        source_bindings=sources,
        conversations=_Conversations(),
        naming=_Naming(),
    )
    context_id = ContextId("context-cancelled-start")
    async with manager:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(manager.start, context_id)
            await recovery.entered.wait()
            tasks.cancel_scope.cancel()
        assert not manager.is_running(context_id)
        assert factory.subscriptions[context_id].close_count == 1
        assert sources.stop_calls == [context_id]
        recovery.block = False
        await manager.start(context_id)
        assert manager.is_running(context_id)


@pytest.mark.anyio
async def test_restart_reconciles_current_obligations_without_history_cursor() -> None:
    context_id = ContextId("context-1")
    first_schedules = _ScheduleReconciler()
    first_deliveries = _DeliveryCatchUp()

    async with _manager(
        _SubscriptionFactory(),
        first_schedules,
        first_deliveries,
    ) as first:
        await first.start(context_id)

    second_schedules = _ScheduleReconciler()
    second_deliveries = _DeliveryCatchUp()
    async with _manager(
        _SubscriptionFactory(),
        second_schedules,
        second_deliveries,
    ) as second:
        await second.start(context_id)

    assert second_schedules.calls == [context_id]
    assert second_deliveries.calls == [context_id]


@pytest.mark.anyio
async def test_start_reconciles_source_bindings_once_with_no_log_advance() -> None:
    sources = _SourceBindings()
    context_id = ContextId("context-idle")
    manager = _manager(
        _SubscriptionFactory(), _ScheduleReconciler(), _DeliveryCatchUp(), sources
    )

    async with manager:
        await manager.start(context_id)
        await _wait_for_count(sources.reconcile_calls, 1)
        await anyio.wait_all_tasks_blocked()

        assert sources.reconcile_calls == [context_id]


@pytest.mark.anyio
async def test_a_held_first_reconcile_neither_holds_start_nor_overlaps_an_advance() -> (
    None
):
    class HeldSources(_SourceBindings):
        def __init__(self) -> None:
            super().__init__()
            self.release_first = anyio.Event()

        async def reconcile(self, context_id: ContextId) -> None:
            await super().reconcile(context_id)
            if len(self.reconcile_calls) == 1:
                await self.release_first.wait()

    factory = _SubscriptionFactory()
    sources = HeldSources()
    context_id = ContextId("context-held")
    manager = _manager(factory, _ScheduleReconciler(), _DeliveryCatchUp(), sources)

    async with manager, anyio.create_task_group() as starting:
        started = anyio.Event()

        async def start() -> None:
            await manager.start(context_id)
            started.set()

        # Every task blocks while the first reconcile is held, so a start that
        # waited on it would still be pending here, however slow the host is.
        starting.start_soon(start)
        await anyio.wait_all_tasks_blocked()
        assert started.is_set()
        assert len(sources.reconcile_calls) == 1

        await factory.subscriptions[context_id].publish(LogPosition(3))
        await anyio.wait_all_tasks_blocked()
        assert len(sources.reconcile_calls) == 1

        sources.release_first.set()
        await anyio.wait_all_tasks_blocked()
        assert len(sources.reconcile_calls) == 2


class _RecordingSources(_SourceBindings):
    """Fail the named reconcile calls, and record how many bindings are held at once."""

    def __init__(self, *failing_calls: int, stop_failure: bool = False) -> None:
        super().__init__()
        self._failing_calls = failing_calls
        self._stop_failure = stop_failure
        self.held = 0
        self.most_held = 0

    async def start(self, context_id: ContextId, task_group: TaskGroup) -> None:
        await super().start(context_id, task_group)
        self.held += 1
        self.most_held = max(self.most_held, self.held)

    async def reconcile(self, context_id: ContextId) -> None:
        await super().reconcile(context_id)
        if len(self.reconcile_calls) in self._failing_calls:
            raise ValueError(f"Source failed for {context_id}")

    async def stop(self, context_id: ContextId) -> None:
        await super().stop(context_id)
        self.held = max(self.held - 1, 0)
        if self._stop_failure:
            raise ValueError(f"Source release failed for {context_id}")


class _Restarting:
    """A supervisor over recording doubles, and what a test reads back from it."""

    def __init__(
        self, sources: _RecordingSources, policy: ObserverRestartPolicy
    ) -> None:
        self.factory = _SubscriptionFactory()
        self.sources = sources
        self.schedules = _ScheduleReconciler()
        self.recovery = _OperationRecovery()
        self.quarantine = ObserverQuarantine()
        self.published: list[object] = []
        self.diagnosed = anyio.Event()
        diagnostics = Mock()

        def publish(diagnostic: object) -> None:
            self.published.append(diagnostic)
            self.diagnosed.set()

        diagnostics.publish.side_effect = publish
        self.manager = ContextObserverSupervisor(
            subscription_factory=self.factory,
            schedule_reconciler=self.schedules,
            delivery_catch_up=_DeliveryCatchUp(),
            schedule_clock=_Clock(),
            operation_recovery=self.recovery,
            source_bindings=sources,
            conversations=_Conversations(),
            naming=_Naming(),
            diagnostics=diagnostics,
            cleanup_timeout_seconds=1,
            restart_policy=policy,
            quarantine=self.quarantine,
        )


_OWNER = ContextId("faulted-observer")
_NO_DELAY = ObserverRestartPolicy(
    attempts=2, first_delay_seconds=0.001, stable_seconds=3600.0
)


async def _wait_for(condition: Callable[[], bool]) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not condition():
            await anyio.sleep(0.001)


@pytest.mark.anyio
@pytest.mark.parametrize("failing_call", [1, 2])
async def test_a_failed_lifetime_is_replaced_only_after_it_has_been_released(
    failing_call: int,
) -> None:
    subject = _Restarting(_RecordingSources(failing_call), _NO_DELAY)
    async with subject.manager:
        await subject.manager.start(_OWNER)
        first = subject.factory.subscriptions[_OWNER]
        if failing_call > 1:
            await _wait_for_count(subject.sources.reconcile_calls, 1)
            await first.publish(LogPosition(1))
        await _wait_for(lambda: len(subject.factory.calls) == 2)

        assert first.close_count == 1
        assert subject.sources.stop_calls == [_OWNER]
        assert subject.sources.most_held == 1
        assert len(subject.published) == 1
        assert subject.manager.is_running(_OWNER)

        await _wait_for(lambda: len(subject.schedules.calls) >= 2)
        await _wait_for_count(subject.sources.reconcile_calls, failing_call + 1)
        await subject.factory.subscriptions[_OWNER].publish(LogPosition(2))
        await _wait_for_count(subject.sources.reconcile_calls, failing_call + 2)

        await subject.manager.start(ContextId("healthy-sibling"))
        assert subject.manager.is_running(ContextId("healthy-sibling"))
    # In-flight operations of this Host are not a lost outcome to settle.
    assert subject.recovery.calls.count(_OWNER) == 1


@pytest.mark.anyio
async def test_a_stop_during_the_backoff_wins() -> None:
    subject = _Restarting(
        _RecordingSources(1),
        ObserverRestartPolicy(
            attempts=2, first_delay_seconds=3600.0, stable_seconds=3600.0
        ),
    )
    async with subject.manager:
        await subject.manager.start(_OWNER)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await subject.diagnosed.wait()
            await subject.manager.stop(_OWNER)

        assert len(subject.factory.calls) == 1
        assert not subject.manager.is_running(_OWNER)
        await subject.manager.start(_OWNER)
        assert subject.manager.is_running(_OWNER)


@pytest.mark.anyio
async def test_past_the_ceiling_a_context_stays_quarantined_until_it_is_stopped() -> (
    None
):
    subject = _Restarting(_RecordingSources(*range(1, 100)), _NO_DELAY)
    async with subject.manager:
        await subject.manager.start(_OWNER)
        await _wait_for(lambda: subject.quarantine.reason(_OWNER) is not None)

        assert not subject.manager.is_running(_OWNER)
        assert len(subject.factory.calls) == _NO_DELAY.attempts + 1
        assert len(subject.published) == _NO_DELAY.attempts + 1
        assert subject.sources.most_held == 1
        with pytest.raises(RuntimeError, match="already running"):
            await subject.manager.start(_OWNER)
        await subject.manager.start(ContextId("healthy-sibling"))
        assert subject.quarantine.reason(ContextId("healthy-sibling")) is None

        await subject.manager.stop(_OWNER)
        assert subject.quarantine.reason(_OWNER) is None


@pytest.mark.anyio
async def test_a_stable_lifetime_clears_the_count_of_earlier_failures() -> None:
    failures = 6
    subject = _Restarting(
        _RecordingSources(*range(1, failures + 1)),
        ObserverRestartPolicy(attempts=1, first_delay_seconds=0.001, stable_seconds=0),
    )
    async with subject.manager:
        await subject.manager.start(_OWNER)
        await _wait_for(lambda: len(subject.factory.calls) == failures + 1)

        assert subject.manager.is_running(_OWNER)
        assert subject.quarantine.reason(_OWNER) is None


@pytest.mark.anyio
async def test_a_failed_cleanup_never_restarts_and_retains_what_it_could_not_release() -> (
    None
):
    subject = _Restarting(_RecordingSources(1, stop_failure=True), _NO_DELAY)
    # The supervisor's own close reports the same retained failure on the way out.
    with pytest.raises((ValueError, ExceptionGroup)):
        async with subject.manager:
            await subject.manager.start(_OWNER)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await subject.diagnosed.wait()

            assert len(subject.factory.calls) == 1
            assert len(subject.published) == 1
            assert subject.quarantine.reason(_OWNER) is not None
            with pytest.raises(ValueError, match="release failed"):
                await subject.manager.stop(_OWNER)
            assert subject.quarantine.reason(_OWNER) is not None


class _BindingsStopFails(_SourceBindings):
    """The named Context's binding stop fails; runtime close is counted."""

    def __init__(self, failing: ContextId) -> None:
        super().__init__()
        self.failing = failing
        self.runtime_closed = 0

    async def stop(self, context_id: ContextId) -> None:
        self.stop_calls.append(context_id)
        if context_id == self.failing:
            raise RuntimeError("binding stop failed")

    async def close(self) -> None:
        self.runtime_closed += 1


@pytest.mark.anyio
async def test_a_failed_close_settles_the_other_context_and_keeps_its_error() -> None:
    """One Context's release failure does not leave another asleep until cancelled."""

    factory = _SubscriptionFactory()
    first = ContextId("context-1")
    second = ContextId("context-2")
    sources = _BindingsStopFails(second)
    manager = _manager(factory, _ScheduleReconciler(), _DeliveryCatchUp(), sources)

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        with pytest.raises(RuntimeError, match="binding stop failed"):
            async with manager:
                await manager.start(first)
                await manager.start(second)

    assert factory.subscriptions[first].close_count == 1
    assert sources.runtime_closed == 1
    assert not manager.is_running(first)
    assert not manager.is_running(second)


@pytest.mark.anyio
async def test_a_cancelled_close_still_settles_on_the_next_close() -> None:
    """A cancelled close is not settlement. The next close finishes both Contexts."""

    factory = _SubscriptionFactory()
    sources = _SourceBindings(block_stop=True)
    manager = _manager(factory, _ScheduleReconciler(), _DeliveryCatchUp(), sources)
    first = ContextId("context-1")
    second = ContextId("context-2")

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with manager:
            await manager.start(first)
            await manager.start(second)
            with anyio.CancelScope() as scope:
                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(manager.close)
                    await sources.stop_started.wait()
                    scope.cancel()
            sources.release_stop.set()
            await manager.close()
            assert not manager.is_running(first)
            assert not manager.is_running(second)
            with pytest.raises(RuntimeError, match="open async context"):
                await manager.start(ContextId("context-3"))

    assert factory.subscriptions[first].close_count == 1
    assert factory.subscriptions[second].close_count == 1


@pytest.mark.anyio
async def test_a_context_stop_leaves_host_naming_running_until_close() -> None:
    """Naming runs in the supervisor group. Stopping one Context does not join it."""

    naming = _HangingNaming()
    factory = _SubscriptionFactory()
    manager = _manager(
        factory,
        _ScheduleReconciler(),
        _DeliveryCatchUp(),
        naming=naming,
    )
    context_id = ContextId("context-1")

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with manager:
            await manager.start(context_id)
            await manager.stop(context_id)
            assert not naming.cancelled.is_set()
            assert not manager.is_running(context_id)

    assert naming.cancelled.is_set()
    assert factory.subscriptions[context_id].close_count == 1
