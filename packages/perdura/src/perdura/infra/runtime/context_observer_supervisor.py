"""Structured schedule and delivery observers owned by active Contexts."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import time
from types import TracebackType
from typing import Protocol, Self

import anyio
from anyio import ClosedResourceError, EndOfStream
from anyio.abc import TaskGroup, TaskStatus
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.infra.runtime.delivery_observer import (
    DeliveryAdvanceSignal,
    DeliveryCatchUp,
    DeliveryObserverRuntime,
)
from perdura.infra.runtime.schedule_service import (
    ScheduleAdvanceSignal,
    ScheduleClock,
    ScheduleReconciler,
    ScheduleService,
)
from perdura.infra.runtime.stop_budget import unwind_seconds
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.actor.domain_command import ObserverPublishFailure
from perdura.kernel.operation.stop_clock import SharedStopClock
from perdura.kernel.operation.task_group_support import unwrap_lone_task_group_failure
from perdura.primitive.identities import ContextId, OccurredAt
from returns.result import Failure, Result


class ContextLogAdvanceSubscriptionFactory(Protocol):
    def __call__(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...


class ContextObserverSupervisorPort(Protocol):
    async def start(self, context_id: ContextId) -> None: ...

    async def stop(self, context_id: ContextId) -> None: ...

    async def close(self) -> None: ...

    def is_running(self, context_id: ContextId) -> bool: ...


class OperationRecoveryCatchUp(Protocol):
    async def catch_up(self, context_id: ContextId) -> None: ...


class EventSourceBindingRuntimePort(Protocol):
    async def start(self, context_id: ContextId, task_group: TaskGroup) -> None: ...

    async def reconcile(self, context_id: ContextId) -> None: ...

    async def stop(self, context_id: ContextId) -> None: ...

    async def close(self) -> None: ...


class PendingConversationDispatcher(Protocol):
    async def dispatch_pending_context_conversation(
        self, context_id: ContextId
    ) -> None: ...


class ConversationRunNaming(Protocol):
    async def name_new_runs(
        self, context_id: ContextId, task_group: TaskGroup
    ) -> None: ...
    def in_flight(self, context_id: ContextId) -> bool: ...


class SubscriptionSpawnDispatch(Protocol):
    def reconcile(self, context_id: ContextId, children: TaskGroup) -> None: ...


class _PrimedScheduleReconciler:
    """Give ScheduleService the synchronous startup result exactly once."""

    def __init__(self, delegate: ScheduleReconciler) -> None:
        self._delegate = delegate
        self._initial_due: OccurredAt | None = None
        self._is_primed = False
        self._is_consumed = False

    def prime(self, initial_due: OccurredAt | None) -> None:
        if self._is_primed:
            raise RuntimeError(
                "_PrimedScheduleReconciler.prime: startup result already assigned"
            )
        self._initial_due = initial_due
        self._is_primed = True

    async def reconcile(self, context_id: ContextId) -> OccurredAt | None:
        if not self._is_primed:
            raise RuntimeError(
                "_PrimedScheduleReconciler.reconcile: startup result is missing; "
                f"context_id={context_id!r}"
            )
        if not self._is_consumed:
            self._is_consumed = True
            return self._initial_due
        return await self._delegate.reconcile(context_id)


@dataclass(frozen=True)
class ObserverRestartPolicy:
    """How a failed observer lifetime is replaced, and when that stops.

    A failure counts towards `attempts` unless the lifetime it ended had stayed
    up for `stable_seconds`, which is what separates a Context failing over and
    over from one that failed once long ago. The delay doubles from
    `first_delay_seconds`, so a repeatedly failing Context cannot spin.
    """

    attempts: int
    first_delay_seconds: float
    stable_seconds: float


OBSERVER_RESTART_POLICY = ObserverRestartPolicy(
    attempts=5, first_delay_seconds=1.0, stable_seconds=300.0
)

_OBSERVERS_STOPPED_REASON = (
    "This Context stopped receiving its schedules, messages and file events after "
    "repeated failures. Restart Perdura to try again."
)


class ObserverQuarantine:
    """The Contexts whose observers have stopped and will not restart by themselves.

    The supervisor is the only writer. It lives apart from the supervisor because
    the read models that show this are composed first.
    """

    def __init__(self) -> None:
        self._contexts: set[ContextId] = set()

    def add(self, context_id: ContextId) -> None:
        self._contexts.add(context_id)

    def discard(self, context_id: ContextId) -> None:
        self._contexts.discard(context_id)

    def reason(self, context_id: ContextId) -> str | None:
        return _OBSERVERS_STOPPED_REASON if context_id in self._contexts else None


class _ObserverLifetime:
    """Everything one observer lifetime owns; a restart builds all of it anew."""

    def __init__(
        self,
        *,
        context_id: ContextId,
        subscription: ContextLogAdvanceSubscription,
        schedule_reconciler: ScheduleReconciler,
        delivery_catch_up: DeliveryCatchUp,
        schedule_clock: ScheduleClock,
    ) -> None:
        self.context_id = context_id
        self.subscription = subscription
        self.schedule_signal = ScheduleAdvanceSignal()
        self.delivery_signal = DeliveryAdvanceSignal()
        self.primed_reconciler = _PrimedScheduleReconciler(schedule_reconciler)
        self.schedule_service = ScheduleService(
            context_id=context_id,
            signal=self.schedule_signal,
            reconciler=self.primed_reconciler,
            clock=schedule_clock,
        )
        self.delivery_observer = DeliveryObserverRuntime(
            context_id=context_id,
            signal=self.delivery_signal,
            executor=delivery_catch_up,
        )


class _ContextServicesEntry:
    """One Context's observers across the lifetimes its one owning task runs."""

    def __init__(self, *, context_id: ContextId) -> None:
        self.context_id = context_id
        self.stop_lock = anyio.Lock()
        self.scope: anyio.CancelScope | None = None
        self.scope_ready = anyio.Event()
        self.finished = anyio.Event()
        self.failure: Exception | None = None
        self.started = False
        self.released = True
        self.lifetime: _ObserverLifetime | None = None
        self.bindings_stopped = False
        self.lifetime_closed = False


class ContextObserverSupervisor:
    """Own one log subscription and observer fanout for every active Context."""

    def __init__(
        self,
        *,
        subscription_factory: ContextLogAdvanceSubscriptionFactory,
        schedule_reconciler: ScheduleReconciler,
        delivery_catch_up: DeliveryCatchUp,
        schedule_clock: ScheduleClock,
        operation_recovery: OperationRecoveryCatchUp,
        source_bindings: EventSourceBindingRuntimePort,
        conversations: PendingConversationDispatcher,
        naming: ConversationRunNaming,
        diagnostics: RuntimeDiagnosticSink,
        cleanup_timeout_seconds: float,
        restart_policy: ObserverRestartPolicy,
        quarantine: ObserverQuarantine,
        stop_clock: SharedStopClock | None = None,
        subscription_spawns: SubscriptionSpawnDispatch | None = None,
    ) -> None:
        if cleanup_timeout_seconds <= 0:
            raise ValueError("Context observer cleanup requires a positive timeout")
        self._diagnostics = diagnostics
        self._cleanup_timeout_seconds = cleanup_timeout_seconds
        self._stop_clock = stop_clock
        self._restart_policy = restart_policy
        self._quarantine = quarantine
        self._subscription_factory = subscription_factory
        self._schedule_reconciler = schedule_reconciler
        self._delivery_catch_up = delivery_catch_up
        self._schedule_clock = schedule_clock
        self._operation_recovery = operation_recovery
        self._subscription_spawns = subscription_spawns
        self._source_bindings = source_bindings
        self._conversations = conversations
        self._naming = naming
        # Naming runs beside the Runs it names and never holds up a close:
        # its tasks live in their own group, cancelled when the supervisor
        # closes.
        self._naming_scope: anyio.CancelScope | None = None
        self._naming_group: TaskGroup | None = None
        self._task_group: TaskGroup | None = None
        self._entries: dict[ContextId, _ContextServicesEntry] = {}
        # When each Context's observers last began a running lifetime: the
        # moment this Host run last opened that Context, first start and
        # restart alike.
        self._opened_at: dict[ContextId, float] = {}
        self._closing = False
        self._closed = False

    def naming_in_flight(self, context_id: ContextId) -> bool:
        """Whether this Context's Run naming is still under way."""

        return self._naming.in_flight(context_id)

    def opened_at(self, context_id: ContextId) -> float | None:
        """When this Host run last opened the Context's observers, if it has."""

        return self._opened_at.get(context_id)

    async def __aenter__(self) -> Self:
        if self._task_group is not None or self._closed or self._closing:
            raise RuntimeError(
                "ContextObserverSupervisor.__aenter__: manager already entered or closed"
            )
        task_group = anyio.create_task_group()
        self._task_group = await task_group.__aenter__()
        await self._task_group.start(self._host_naming)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        task_group = self._task_group
        if task_group is None:
            return
        close_error: BaseException | None = None
        exit_type = exc_type
        exit_value = exc_value
        exit_traceback = traceback
        try:
            with anyio.CancelScope(shield=True):
                await self.close()
        except BaseException as error:
            close_error = error
            # A close that itself failed must cancel leftover children.
            # anyio waits them out when this exit value stays None, so a
            # Context still in sleep_forever would join only on an outside cancel.
            if exit_value is None:
                exit_type = type(error)
                exit_value = error
                exit_traceback = error.__traceback__
        group_error: BaseException | None = None
        try:
            self._task_group = None
            await task_group.__aexit__(exit_type, exit_value, exit_traceback)
        except BaseException as error:
            group_error = error
        if close_error is not None:
            if group_error is not None:
                raise close_error from group_error
            raise close_error
        if group_error is not None:
            raise group_error

    def is_running(self, context_id: ContextId) -> bool:
        entry = self._entries.get(context_id)
        return entry is not None and not entry.finished.is_set()

    async def start(self, context_id: ContextId) -> None:
        task_group = self._require_open_task_group("start")
        if context_id in self._entries:
            raise RuntimeError(
                "ContextObserverSupervisor.start: Context observers already running; "
                f"context_id={context_id!r}"
            )

        entry = _ContextServicesEntry(context_id=context_id)
        self._entries[context_id] = entry
        try:
            await task_group.start(self._run_context, entry)
        except BaseException:
            self._entries.pop(context_id, None)
            raise

    async def stop(self, context_id: ContextId) -> None:
        entry = self._entries.get(context_id)
        if entry is None:
            return
        async with entry.stop_lock:
            await entry.scope_ready.wait()
            if entry.scope is not None:
                entry.scope.cancel()
            await entry.finished.wait()
            # The owning task may have left without finishing release.
            # `finished` only means that task returned; settlement is `released`.
            if not entry.released:
                await self._release_entry(entry, entry.lifetime)
            if not entry.released:
                if entry.failure is not None:
                    raise entry.failure
                raise RuntimeError("Context observer cleanup did not finish")
            self._quarantine.discard(context_id)
            if self._entries.get(context_id) is entry:
                del self._entries[context_id]

    async def _run_context(
        self,
        entry: _ContextServicesEntry,
        *,
        task_status: TaskStatus[None],
    ) -> None:
        """Run one lifetime at a time, replacing a failed one up to the policy's bound.

        This task is the only one that starts a lifetime, and it starts the next
        only after the last has joined its children and released its subscription
        and binding, so two can never overlap. `stop` cancels the scope around all
        of it, so a stop or close wins at any point, the backoff included. A log
        advance reaches only a running lifetime and so can restart nothing.
        """

        policy = self._restart_policy
        context_id = entry.context_id
        failures = 0
        try:
            with anyio.CancelScope() as scope:
                entry.scope = scope
                entry.scope_ready.set()
                while True:
                    began_at = anyio.current_time()
                    try:
                        await self._run_lifetime(entry, task_status)
                    except Exception as error:
                        entry.failure = error
                        if not entry.started:
                            raise
                        if anyio.current_time() - began_at >= policy.stable_seconds:
                            failures = 0
                        failures += 1
                        if not entry.released or failures > policy.attempts:
                            self._quarantine.add(context_id)
                            self._publish_failure(context_id, error, delay=None)
                            return
                        delay = policy.first_delay_seconds * 2 ** (failures - 1)
                        self._publish_failure(context_id, error, delay=delay)
                        await anyio.sleep(delay)
        finally:
            entry.finished.set()

    async def _run_lifetime(
        self, entry: _ContextServicesEntry, task_status: TaskStatus[None]
    ) -> None:
        context_id = entry.context_id
        # A stop holds this lock from before it cancels until this task has left,
        # so no new lifetime begins under a stop already on its way.
        async with entry.stop_lock:
            lifetime = _ObserverLifetime(
                context_id=context_id,
                subscription=self._subscription_factory(context_id),
                schedule_reconciler=self._schedule_reconciler,
                delivery_catch_up=self._delivery_catch_up,
                schedule_clock=self._schedule_clock,
            )
            entry.lifetime = lifetime
            entry.released = False
            entry.bindings_stopped = False
            entry.lifetime_closed = False
        try:
            async with unwrap_lone_task_group_failure():
                async with anyio.create_task_group() as children:
                    # Recovery settles what a previous Host left running. On a
                    # restart this Host's own executions are still running, and
                    # their operations are in flight rather than lost.
                    if not entry.started:
                        await self._operation_recovery.catch_up(context_id)
                    await self._source_bindings.start(context_id, children)
                    await lifetime.delivery_observer.startup()
                    await self._conversations.dispatch_pending_context_conversation(
                        context_id
                    )
                    await self._name_new_runs(context_id)
                    initial_due = await self._schedule_reconciler.reconcile(context_id)
                    lifetime.primed_reconciler.prime(initial_due)
                    await children.start(self._run_schedule, lifetime)
                    await children.start(self._run_delivery, lifetime)
                    # Started last and not awaited: its first reconcile
                    # submits and reads the filesystem, and the residency
                    # coordinator awaits this start for one Context at a
                    # time. A failure there is any later reconcile's
                    # failure, reported rather than refusing the start.
                    children.start_soon(self._run_fanout, lifetime, children)
                    self._opened_at[context_id] = time()
                    if not entry.started:
                        entry.started = True
                        task_status.started()
                    await anyio.sleep_forever()
        finally:
            await self._release_entry(entry, lifetime)

    def _publish_failure(
        self, context_id: ContextId, error: Exception, *, delay: float | None
    ) -> None:
        """State one failure once, and what happens next."""

        outcome = "not restarted" if delay is None else f"restarting in {delay:g}s"
        self._diagnostics.publish(
            RuntimeDiagnosticDraft(
                severity=RuntimeDiagnosticSeverity.ERROR,
                code=RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED,
                occurred_at=time(),
                context_id=context_id,
                summary=f"Context observers stopped ({type(error).__name__}); {outcome}",
            )
        )

    async def close(self) -> None:
        # `_closing` rejects new work immediately. `_closed` means every
        # Context still owned, and the source bindings, have been settled.
        # A failure or cancellation leaves that work for the next close.
        if self._closed:
            return
        self._closing = True
        if self._naming_scope is not None:
            self._naming_scope.cancel()
        first: Exception | None = None
        rest: list[Exception] = []
        for context_id in tuple(reversed(self._entries)):
            try:
                await self.stop(context_id)
            except Exception as error:
                if first is None:
                    first = error
                else:
                    rest.append(error)
        try:
            await self._source_bindings.close()
        except Exception as error:
            if first is None:
                first = error
            else:
                rest.append(error)
        if first is not None:
            if rest:
                raise first from BaseExceptionGroup(
                    "later Context observer close failures", rest
                )
            raise first
        self._closed = True

    async def _host_naming(self, *, task_status: TaskStatus[None]) -> None:
        with anyio.CancelScope() as scope:
            self._naming_scope = scope
            async with anyio.create_task_group() as group:
                self._naming_group = group
                task_status.started()
                await anyio.sleep_forever()

    async def _name_new_runs(self, context_id: ContextId) -> None:
        group = self._naming_group
        if group is None or self._closed or self._closing:
            return
        await self._naming.name_new_runs(context_id, group)

    async def _run_fanout(self, entry: _ObserverLifetime, children: TaskGroup) -> None:
        # An idle Context's log may never advance again, and its active
        # subscriptions still need their watcher and first reading. Reconciling
        # here keeps this one task the only caller, so no two reconciles overlap;
        # an advance committed meanwhile waits in the subscription.
        await self._source_bindings.reconcile(entry.context_id)
        if self._subscription_spawns is not None:
            self._subscription_spawns.reconcile(entry.context_id, children)
        await self._fanout(entry, children)

    async def _run_schedule(
        self, entry: _ObserverLifetime, *, task_status: TaskStatus[None]
    ) -> None:
        task_status.started()
        await entry.schedule_service.run()

    async def _run_delivery(
        self, entry: _ObserverLifetime, *, task_status: TaskStatus[None]
    ) -> None:
        task_status.started()
        await self._consume_delivery(entry)

    async def _fanout(self, entry: _ObserverLifetime, children: TaskGroup) -> None:
        while True:
            try:
                through_position = await entry.subscription.receive()
            except (ClosedResourceError, EndOfStream):
                return
            self._require_publish_success(
                entry.schedule_signal.publish(through_position)
            )
            self._require_publish_success(
                entry.delivery_signal.publish(through_position)
            )
            await self._source_bindings.reconcile(entry.context_id)
            if self._subscription_spawns is not None:
                self._subscription_spawns.reconcile(entry.context_id, children)
            await self._conversations.dispatch_pending_context_conversation(
                entry.context_id
            )
            await self._name_new_runs(entry.context_id)

    @staticmethod
    async def _consume_delivery(entry: _ObserverLifetime) -> None:
        while True:
            try:
                await entry.delivery_observer.process_next()
            except (ClosedResourceError, EndOfStream):
                return

    @staticmethod
    def _require_publish_success(
        result: Result[None, ObserverPublishFailure],
    ) -> None:
        if isinstance(result, Failure):
            failure = result.failure()
            raise RuntimeError(
                "ContextObserverSupervisor._fanout: observer signal rejected log advance; "
                f"location={failure.location!r} reason={failure.reason!r} "
                f"through_position={failure.through_position!r}"
            )

    @staticmethod
    async def _close_lifetime(entry: _ObserverLifetime) -> None:
        await entry.subscription.aclose()
        await entry.schedule_signal.aclose()
        await entry.delivery_signal.aclose()

    async def _settle_step(
        self, operation: Awaitable[None], mark: Callable[[], None]
    ) -> None:
        """Run one release inside the shared allowance.

        The shield keeps an outside cancellation from skipping the step.
        The allowance is recomputed here, so two steps do not add a second
        clock. The mark happens before that shield ends: a zero allowance
        can cancel the scope after a step that has already returned.
        """

        completed = False
        with (
            anyio.CancelScope(shield=True),
            anyio.move_on_after(
                unwind_seconds(self._stop_clock, self._cleanup_timeout_seconds)
            ),
        ):
            await operation
            completed = True
            mark()
        if not completed:
            raise TimeoutError("Context observer cleanup exceeded its Host budget")

    async def _release_entry(
        self,
        entry: _ContextServicesEntry,
        lifetime: _ObserverLifetime | None,
    ) -> None:
        """Stop bindings and close the lifetime. One failure does not skip the other."""

        if entry.released:
            return
        error: Exception | None = None
        if not entry.bindings_stopped:
            try:
                await self._settle_step(
                    self._source_bindings.stop(entry.context_id),
                    lambda: setattr(entry, "bindings_stopped", True),
                )
            except Exception as caught:
                error = caught
        if lifetime is not None and not entry.lifetime_closed:
            try:
                await self._settle_step(
                    self._close_lifetime(lifetime),
                    lambda: setattr(entry, "lifetime_closed", True),
                )
            except Exception as caught:
                if error is None:
                    error = caught
        if entry.bindings_stopped and (lifetime is None or entry.lifetime_closed):
            entry.released = True
            return
        if error is not None and entry.failure is None:
            entry.failure = error
        if error is not None:
            raise error
        raise RuntimeError("Context observer cleanup did not finish")

    def _require_open_task_group(self, operation: str) -> TaskGroup:
        task_group = self._task_group
        if task_group is None or self._closed or self._closing:
            raise RuntimeError(
                "ContextObserverSupervisor requires an open async context; "
                f"operation={operation!r} closed={self._closed!r}"
            )
        return task_group


__all__ = [
    "OBSERVER_RESTART_POLICY",
    "ContextLogAdvanceSubscriptionFactory",
    "ContextObserverSupervisor",
    "ContextObserverSupervisorPort",
    "ConversationRunNaming",
    "EventSourceBindingRuntimePort",
    "ObserverQuarantine",
    "ObserverRestartPolicy",
    "OperationRecoveryCatchUp",
    "PendingConversationDispatcher",
]
