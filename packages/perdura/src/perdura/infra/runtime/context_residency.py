"""Host resource lifetimes over the canonical ready Context directory."""

from collections.abc import Awaitable, Callable, Iterable
from functools import partial
from math import inf
from time import time
from types import FunctionType, MethodType
from typing import Protocol

from anyio import (
    CancelScope,
    Event,
    create_task_group,
    current_time,
    move_on_after,
)
from anyio.abc import TaskGroup
from perdura.abi.context import ContextLifecycle
from perdura.abi.observability import ContextOwnerFailure
from perdura.abi.plugin.host_ports import (
    ContextReleaseIntent,
    PluginKernelOpContextScope,
    bind_context_release_intent,
)
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextLineageNotOpen,
    ContextRuntimeUnavailableError,
    DamagedRow,
)
from perdura.app.resting_contexts import ContextRest
from perdura.infra.process.exhausted_resource import (
    TRY_AGAIN_SECONDS,
    failure_to_try_again,
)
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.stop_budget import unwind_seconds
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import ContextChanges
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.open_code import has_open_code
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.context.resolution import BuiltContext, ResolvedContext
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.operation.stop_clock import SharedStopClock
from perdura.primitive.identities import ContextId


class ResidentContexts(ContextReads, Protocol):
    async def now(self, context_id: ContextId) -> ContextNow: ...
    async def open_again(self, context_id: ContextId) -> ContextOwnerFailure | None: ...


class ContextChangeReceiver(Protocol):
    async def receive(self) -> ContextChanges: ...
    async def aclose(self) -> None: ...


class ContextTransportResidency(Protocol):
    async def open(self, *, context_id: ContextId, state: object) -> None: ...
    async def release(self, context_id: ContextId) -> None: ...


class ContextMemoryResidency(Protocol):
    async def ensure(self, configuration: ResolvedContext) -> object: ...
    async def release_context(self, context_id: ContextId) -> None: ...


class ContextClosingOperations(Protocol):
    async def begin_settlement(self, context_id: ContextId) -> None: ...
    async def descendants_closed(self, context_id: ContextId) -> bool: ...
    async def finalize(self, context_id: ContextId, expected_revision: int) -> None: ...


class ContextResidencyView(Protocol):
    @property
    def driver_registry(self) -> PluginKernelOpContextScope: ...


class SessionHoldingDrivers(Protocol):
    def holds_sessions(self, context_id: ContextId) -> bool: ...


class MaterializedView(Protocol):
    @property
    def driver_registry(self) -> SessionHoldingDrivers: ...


class ContextResidencyConfigurations(Protocol):
    async def require_context_access(self, context_id: ContextId) -> None: ...
    async def read_configuration(self, state: ContextNow) -> ResolvedContext: ...
    async def prepare_configuration(
        self, configuration: ResolvedContext
    ) -> BuiltContext: ...
    def runtime_for(self, configuration: BuiltContext) -> ContextResidencyView: ...
    def materialized_runtimes(
        self, context_id: ContextId
    ) -> tuple[MaterializedView, ...]: ...
    async def release_views(self, context_id: ContextId) -> None: ...


class ContextResidencyObservers(Protocol):
    async def start(self, context_id: ContextId) -> None: ...
    async def stop(self, context_id: ContextId) -> None: ...


class ContextResidencyCoordinator:
    """Own volatile driver, transport and observer scopes, without a domain mirror.

    A Context that rests has none of them and no owner. It opens at the commit
    that gives it something to do, and closes again once it has rested for
    ``rest_seconds``.
    """

    def __init__(
        self,
        *,
        instance: Callable[[], InstanceRows],
        contexts: ResidentContexts,
        configurations: ContextResidencyConfigurations,
        memory: ContextMemoryResidency,
        transports: ContextTransportResidency,
        observers: ContextResidencyObservers,
        closing: ContextClosingOperations,
        rests: Callable[[ContextId], Awaitable[ContextRest]],
        release_owner: Callable[[ContextId], Awaitable[bool]],
        holds_process: Callable[[ContextId], bool],
        rest_seconds: float,
        reclaim_cache: Callable[[], Awaitable[None]],
        evict_environment: Callable[
            [ContextId, Callable[[], Awaitable[bool]]], Awaitable[bool]
        ],
        subscribe: Callable[[], ContextChangeReceiver],
        diagnostics: RuntimeDiagnosticSink,
        cleanup_timeout_seconds: float,
        stop_clock: SharedStopClock | None = None,
    ) -> None:
        if cleanup_timeout_seconds <= 0:
            raise ValueError("Context residency cleanup timeout must be positive")
        self._instance = instance
        self._contexts = contexts
        self._configurations = configurations
        self._memory = memory
        self._transports = transports
        self._observers = observers
        self._closing = closing
        self._rests = rests
        # Closes the owner unless a Command is with it; True when none is left.
        self._release_owner = release_owner
        self._holds_process = holds_process
        self._rest_seconds = rest_seconds
        # Since when each Context that may have an owner has committed nothing.
        self._quiet_since: dict[ContextId, float] = {}
        self._reclaim_cache = reclaim_cache
        self._evict_environment = evict_environment
        # CLOSED Contexts whose environment this coordinator already evicted.
        self._environments_evicted: set[ContextId] = set()
        self._subscribe = subscribe
        self._diagnostics = diagnostics
        self._cleanup_timeout_seconds = cleanup_timeout_seconds
        self._stop_clock = stop_clock
        self._opened: dict[ContextId, list[ContextResidencyView]] = {}
        self._observers_started: set[ContextId] = set()
        # Contexts every wake visits again, whichever Context advanced: one
        # whose last visit failed, one still closing, and each open child
        # Agent, whose reclaim is asked at every log advance.
        self._revisit: set[ContextId] = set()
        # What each Context lacked whose last visit can succeed later. It is
        # visited again after a delay: the resource returns without an advance.
        self._tried_again: dict[ContextId, ContextOwnerFailure] = {}
        # Each Context whose close began and did not finish, with the failures
        # stated of it. It is tried again after a delay: nothing else needs to
        # advance.
        self._unfinished_closes: dict[ContextId, set[str]] = {}
        # The damaged row each Context's last visit met, which is stated once.
        self._damaged: dict[ContextId, DamagedRow] = {}
        # The record each Context's last visit read; None for a CLOSED one.
        self._records: dict[ContextId, ContextRecord | None] = {}
        # Transport opens waiting on a profile owner lock. Close cancels the
        # one for a closing Context so that close can stop the startup holding
        # the lock instead of waiting behind it.
        self._transport_open_scopes: dict[ContextId, CancelScope] = {}

    async def run(self) -> None:
        subscription = self._subscribe()
        try:
            due: frozenset[ContextId] | None = None
            while True:
                # A wake during this pass, including close while a transport
                # open is waiting, is due next. Wait only when the pass
                # observed nothing, so an idle Host does not reconcile forever.
                changes = await self._reconcile_watching(subscription, due)
                due = self._concerned(
                    changes or (await self._next_changes(subscription),)
                )
        finally:
            with CancelScope(shield=True):
                await self._release(None, subscription.aclose)
                # Host exit keeps a live Context's durable leases. Archive
                # settlement calls ``_close`` without this binding, so it
                # still drops them. The binding is this task's close, not
                # the shared stop clock: an archive already running does
                # not observe it.
                with bind_context_release_intent(ContextReleaseIntent.HOST_EXIT):
                    for context_id in tuple(self._opened):
                        await self._close(context_id)

    async def _next_changes(
        self, subscription: ContextChangeReceiver
    ) -> ContextChanges:
        """Wait for the next advance, closing what stays quiet meanwhile.

        Contexts that are tried again after a delay end the wait as well.
        """

        failed = frozenset((*self._tried_again, *self._unfinished_closes))
        again = current_time() + TRY_AGAIN_SECONDS if failed else inf
        while True:
            quiet = min(self._quiet_since.values(), default=inf)
            with CancelScope(deadline=min(quiet + self._rest_seconds, again)):
                return await subscription.receive()
            if current_time() >= again:
                return ContextChanges(failed)
            await self._close_resting()

    async def _close_resting(self) -> None:
        """Close every owner that was quiet long enough and has nothing to do.

        What only a process keeps is not lost: a Context stays open while its
        code still has one, a driver holds a session for it or a Plugin that
        Perdura does not ship has started for it. A commit that arrives while
        one closes is received next, and opens it again.
        """

        now = current_time()
        for context_id, since in tuple(self._quiet_since.items()):
            if now - since < self._rest_seconds:
                continue
            # Asked again after another rest, unless it closes here.
            self._quiet_since[context_id] = now
            try:
                if (
                    self._holds_process(context_id)
                    or any(
                        view.driver_registry.holds_sessions(context_id)
                        for view in self._configurations.materialized_runtimes(
                            context_id
                        )
                    )
                    or await self._rests(context_id) is not ContextRest.RESTS
                ):
                    continue
                # Its durable leases stay, as when the Host exits.
                with bind_context_release_intent(ContextReleaseIntent.HOST_EXIT):
                    closed = await self._close(context_id)
                if closed and await self._release_owner(context_id):
                    del self._quiet_since[context_id]
            except Exception as error:
                self._report_unreconciled(context_id, error)

    @staticmethod
    def _concerned(changes: Iterable[ContextChanges]) -> frozenset[ContextId] | None:
        """The Contexts these advances name; None means every Context.

        An advance that names none is Instance or Host state, which any
        Context's residency may read.
        """

        named: set[ContextId] = set()
        for change in changes:
            if change.unscoped or not change.contexts:
                return None
            named |= change.contexts
        return frozenset(named)

    def _record_read(self, context_id: ContextId, record: ContextRecord | None) -> None:
        """Revisit the descendants of a Context whose record changed.

        A descendant reads its ancestors' lifecycle and settings, and nothing
        else of them; None is the record of a CLOSED Context, which is not read.
        """

        if (
            context_id in self._records
            and self._records[context_id] is not record
            and self._records[context_id] != record
        ):
            self._revisit.update(
                self._instance().contexts.descendant_context_ids(context_id)
            )
        self._records[context_id] = record

    async def reconcile(self, due: frozenset[ContextId] | None = None) -> None:
        """Bring Contexts to the residency they record.

        Visits every Context without `due`; with it, the due Contexts and those
        to revisit.
        """

        for entry in self._instance().contexts.entries:
            context_id = entry.intent.context_id
            if entry.phase is not ContextProvisioningPhase.READY:
                self._tried_again.pop(context_id, None)
                self._unfinished_closes.pop(context_id, None)
                self._revisit.discard(context_id)
                self._records.pop(context_id, None)
                self._quiet_since.pop(context_id, None)
                continue
            if not (due is None or context_id in due or context_id in self._revisit):
                continue
            if due is not None and context_id in due:
                self._quiet_since[context_id] = current_time()
            else:
                self._quiet_since.setdefault(context_id, current_time())
            # Kept until the visit finishes with nothing left to do.
            self._revisit.add(context_id)
            lacked = self._tried_again.pop(context_id, None)
            damaged = self._damaged.pop(context_id, None)
            try:
                refused = await self._contexts.open_again(context_id)
                if refused is not None:
                    self._tried_again[context_id] = refused
                    continue
                state = await self._contexts.now(context_id)
                if state.record.lifecycle is not ContextLifecycle.CLOSING:
                    self._unfinished_closes.pop(context_id, None)
                if state.record.lifecycle is ContextLifecycle.CLOSED:
                    # Nothing runs in a CLOSED Context, so its owner stays
                    # closed until something reads or reopens it.
                    self._record_read(context_id, None)
                    self._quiet_since.pop(context_id, None)
                    evicted = await self._evict_closed_environment(context_id)
                    if await self._close(context_id) and evicted:
                        self._revisit.discard(context_id)
                    continue
                self._environments_evicted.discard(context_id)
                self._record_read(context_id, state.record)
                if state.record.lifecycle is ContextLifecycle.CLOSING:
                    await self._settle_closing(context_id)
                    continue
                child = entry.intent.layer is AgentRole.CHILD
                if child or context_id not in self._observers_started:
                    # Asked before its views open, so a Host start opens
                    # neither one at rest nor a child that is over.
                    rest = await self._rests(context_id)
                    if rest is ContextRest.CLOSES:
                        await self._settle_closing(context_id)
                        continue
                    if (
                        rest is ContextRest.RESTS
                        and context_id not in self._observers_started
                    ):
                        if not child:
                            self._revisit.discard(context_id)
                        continue
                state, configuration = await self._configuration_for_current_state(
                    context_id, state
                )
                if state.record.lifecycle is ContextLifecycle.CLOSING:
                    await self._settle_closing(context_id)
                    continue
                if configuration is None:
                    raise RuntimeError("Open Context configuration is unavailable")
                view = self._configurations.runtime_for(configuration)
                await self._open_view(context_id, view)
                await self._memory.ensure(configuration)
                if await self._open_transports(context_id, state):
                    await self._settle_closing(context_id)
                    continue
                if context_id not in self._observers_started:
                    await self._observers.start(context_id)
                    self._observers_started.add(context_id)
                if entry.intent.layer is not AgentRole.CHILD:
                    self._revisit.discard(context_id)
            except ContextAccessDenied as error:
                if (
                    isinstance(error, ContextLineageNotOpen)
                    and error.refusal.context_id == context_id
                    and error.refusal.lifecycle is ContextLifecycle.CLOSING
                ):
                    await self._settle_closing(context_id)
                elif await self._close(context_id):
                    self._revisit.discard(context_id)
            except Exception as error:
                failure = failure_to_try_again(error)
                if failure is not None:
                    self._tried_again[context_id] = failure
                    if failure is lacked or isinstance(
                        error, ContextRuntimeUnavailableError
                    ):
                        # Stated already, the latter by the owner of its store.
                        continue
                if (
                    isinstance(error, ContextRuntimeUnavailableError)
                    and error.record is not None
                ):
                    self._damaged[context_id] = error.record
                    if error.record == damaged:
                        continue
                self._report_unreconciled(context_id, error)

    def _report_unreconciled(self, context_id: ContextId, error: Exception) -> None:
        cause = (
            error.agent_sentence
            if isinstance(error, ContextRuntimeUnavailableError)
            else type(error).__name__
        )
        self._state_failure(
            context_id, f"Context residency could not reconcile: {cause}"
        )

    def _state_failure(self, context_id: ContextId | None, summary: str) -> None:
        """Record a failure, once for all attempts of one close."""

        if context_id is not None:
            stated = self._unfinished_closes.get(context_id)
            if stated is not None:
                if summary in stated:
                    return
                stated.add(summary)
        self._diagnostics.publish(
            RuntimeDiagnosticDraft(
                severity=RuntimeDiagnosticSeverity.ERROR,
                code=RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED,
                occurred_at=time(),
                context_id=context_id,
                summary=summary,
            )
        )

    async def _evict_closed_environment(self, context_id: ContextId) -> bool:
        """Evict a CLOSED Context's venv once; its install record stays as state.

        Host start reaches every CLOSED Context, so an eviction a crash
        interrupted is finished then.
        """

        if context_id in self._environments_evicted:
            return True

        async def still_closed() -> bool:
            state = await self._contexts.now(context_id)
            return state.record.lifecycle is ContextLifecycle.CLOSED

        try:
            await self._evict_environment(context_id, still_closed)
        except Exception as error:
            self._state_failure(
                context_id,
                "Closed Context environment could not be evicted "
                f"({type(error).__name__})",
            )
            return False
        self._environments_evicted.add(context_id)
        return True

    async def _configuration_for_current_state(
        self, context_id: ContextId, state: ContextNow
    ) -> tuple[ContextNow, BuiltContext | None]:
        for attempt in range(3):
            if state.record.lifecycle is ContextLifecycle.CLOSING:
                return state, None
            try:
                await self._configurations.require_context_access(context_id)
                configuration = await self._configurations.read_configuration(state)
                # Building a view can take long, and admits nothing: every other
                # change of a Context goes on meanwhile.
                return state, await self._configurations.prepare_configuration(
                    configuration
                )
            except ContextAccessDenied:
                current = await self._contexts.now(context_id)
                if current.record.lifecycle is ContextLifecycle.CLOSING:
                    return current, None
                raise
            except ContextCommandRefused:
                if attempt == 2:
                    raise
                state = await self._contexts.now(context_id)
        raise AssertionError("Context residency refresh loop did not return")

    async def _reconcile_watching(
        self,
        subscription: ContextChangeReceiver,
        due: frozenset[ContextId] | None,
    ) -> list[ContextChanges]:
        """Reconcile once, and let a close wake interrupt a blocked transport open.

        The return holds the advances that arrived during the pass. The caller
        reconciles them without waiting, because their wake was consumed here.
        """

        finished = Event()
        woke: list[ContextChanges] = []
        receive_error: Exception | None = None

        async def once() -> None:
            try:
                await self.reconcile(due)
            finally:
                finished.set()

        async def watch() -> None:
            nonlocal receive_error
            try:
                # Keep receiving until this pass ends. One non-close event
                # must not occupy the only wake slot while open is blocked.
                while not finished.is_set():
                    woke.append(await subscription.receive())
                    await self._preempt_closing_transport_opens()
            except Exception as error:
                receive_error = error
                # Without notifications a blocked open cannot observe close.
                # Unwind this pass and let run's existing finally release its
                # owners before propagating the original subscription error.
                task_group.cancel_scope.cancel()

        async def stop_when_done(group: TaskGroup) -> None:
            await finished.wait()
            # Cancelling from a child stops the watcher. The host task stays
            # outside this scope's next checkpoint.
            group.cancel_scope.cancel()

        async with create_task_group() as task_group:
            task_group.start_soon(once)
            task_group.start_soon(watch)
            task_group.start_soon(stop_when_done, task_group)
        if receive_error is not None:
            raise receive_error
        return woke

    async def _preempt_closing_transport_opens(self) -> None:
        for entry in tuple(self._instance().contexts.entries):
            if entry.phase is not ContextProvisioningPhase.READY:
                continue
            context_id = entry.intent.context_id
            if context_id not in self._transport_open_scopes:
                continue
            try:
                state = await self._contexts.now(context_id)
            except ContextRuntimeUnavailableError:
                # A quarantined or excluded owner cannot be seen closing. Its
                # open is not this wake's to cancel, and the reconcile pass
                # that owns it already reports the failure; one Context's
                # owner must not end residency for the rest.
                continue
            scope = self._transport_open_scopes.get(context_id)
            if scope is not None and state.record.lifecycle is ContextLifecycle.CLOSING:
                scope.cancel()

    async def _open_transports(self, context_id: ContextId, state: object) -> bool:
        """Open transports. True means close cancelled the open and must settle.

        The scope cancels only this wait. The startup holding the profile
        owner lock is a different task; close joins that task through the
        driver that owns the session, before transport release.
        """

        scope = CancelScope()
        self._transport_open_scopes[context_id] = scope
        try:
            with scope:
                await self._transports.open(context_id=context_id, state=state)
        finally:
            self._transport_open_scopes.pop(context_id, None)
        if not scope.cancel_called:
            return False
        current = await self._contexts.now(context_id)
        if current.record.lifecycle is ContextLifecycle.CLOSING:
            return True
        raise RuntimeError("Context transport open was cancelled before it finished")

    async def _settle_closing(self, context_id: ContextId) -> None:
        self._unfinished_closes.setdefault(context_id, set())
        await self._closing.begin_settlement(context_id)
        current = await self._contexts.now(context_id)
        if current.record.lifecycle is not ContextLifecycle.CLOSING:
            raise ValueError("Context changed during close settlement")
        if await self._contexts.read(
            context_id, has_open_code
        ) or not await self._closing.descendants_closed(context_id):
            # The commit that ends the code or closes the descendant wakes this.
            del self._unfinished_closes[context_id]
            return
        if await self._close(context_id):
            await self._release(None, self._reclaim_cache)
            await self._closing.finalize(context_id, current.record.revision)
            del self._unfinished_closes[context_id]

    async def _open_view(
        self, context_id: ContextId, view: ContextResidencyView
    ) -> None:
        views = self._opened.setdefault(context_id, [])
        if any(existing is view for existing in views):
            return
        try:
            await view.driver_registry.open_context(context_id)
        except BaseException:
            with (
                CancelScope(shield=True),
                move_on_after(self._release_timeout()),
            ):
                await view.driver_registry.release_context(context_id)
            raise
        views.append(view)

    async def retain_view(
        self, context_id: ContextId, view: ContextResidencyView
    ) -> None:
        """Admit a restored resource's view into the existing Context scope."""
        await self._open_view(context_id, view)

    def _release_timeout(self) -> float:
        return unwind_seconds(self._stop_clock, self._cleanup_timeout_seconds)

    async def _close(self, context_id: ContextId) -> bool:
        observers_stopped = await self._release(
            context_id, partial(self._observers.stop, context_id)
        )
        released = observers_stopped
        views = self._opened.get(context_id, [])
        # Driver release stops and joins an in-flight startup before transport
        # release. That startup holds the profile owner lock inside connect;
        # transport release waits on the same lock and cannot cancel it.
        drivers_settled = True
        for view in reversed(views):
            settled = await self._release_drivers(context_id, view.driver_registry)
            drivers_settled = settled and drivers_settled
            released = settled and released
        for release in (
            partial(self._transports.release, context_id),
            partial(self._memory.release_context, context_id),
        ):
            released = await self._release(context_id, release) and released
        # The fanout still reads through this view until stop joins, and a
        # driver that failed still owes that settlement. Either one keeps
        # the view; dropping it would let the next close finish without it.
        if observers_stopped and drivers_settled:
            released = (
                await self._release(
                    context_id,
                    partial(self._configurations.release_views, context_id),
                )
                and released
            )
        self._observers_started.discard(context_id)
        if released:
            self._opened.pop(context_id, None)
        return released

    async def _release(
        self, context_id: ContextId | None, release: Callable[[], Awaitable[None]]
    ) -> bool:
        try:
            finished = False

            async def invoke() -> None:
                nonlocal finished
                await release()
                finished = True

            # A spent allowance still starts the release. An instant release
            # finishes; one that waits is abandoned. Completion, not the
            # scope flag, decides the outcome: a zero allowance cancels the
            # scope before a release that has already returned.
            with (
                CancelScope(shield=True),
                move_on_after(self._release_timeout()),
            ):
                await invoke()
            if not finished:
                raise TimeoutError("Context residency cleanup exceeded its Host budget")
            return True
        except Exception as error:
            callback = release.func if isinstance(release, partial) else release
            callback_name = (
                callback.__qualname__
                if isinstance(callback, FunctionType | MethodType)
                else type(callback).__qualname__
            )
            self._state_failure(
                context_id,
                "Context residency cleanup failed "
                f"({type(error).__name__}); release={callback_name}",
            )
            return False

    async def _release_drivers(self, context_id: ContextId, registry: object) -> bool:
        """Release every driver, including after one of them fails or times out."""

        try:
            if isinstance(registry, RuntimeDriverRegistry):
                await registry.release_context(
                    context_id,
                    allowance=(
                        None if self._stop_clock is None else self._release_timeout
                    ),
                )
            else:
                release = getattr(registry, "release_context", None)
                if release is None:
                    raise RuntimeError(
                        "Context driver registry cannot release a Context"
                    )
                await release(context_id)
            return True
        except Exception as error:
            self._state_failure(
                context_id,
                "Context residency cleanup failed "
                f"({type(error).__name__}); release=driver_registry.release_context",
            )
            return False
