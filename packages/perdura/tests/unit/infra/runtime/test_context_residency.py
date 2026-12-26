"""Host residency starts from canonical directory state and releases every owner."""

import errno
from dataclasses import replace

import pytest
from anyio import (
    Event,
    create_task_group,
    fail_after,
    get_cancelled_exc_class,
    sleep_forever,
)
from anyio.lowlevel import checkpoint
from helpers.context_execution import (
    responsible_descriptor,
)
from helpers.held_contexts import HeldContext
from helpers.instance_rows import instance_rows, with_views
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.observability import ContextOwnerFailure
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.resting_contexts import ContextRest
from perdura.bootstrap.application_host import ShutdownClock
from perdura.infra.runtime import context_residency
from perdura.infra.runtime.context_residency import (
    ContextResidencyCoordinator,
    ContextResidencyView,
)
from perdura.infra.runtime.stop_budget import HOST_STOP_CONTEXT_UNWIND_CEILING_SECONDS
from perdura.kernel.actor.log_advance import ContextChanges
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.lifecycle_commands import (
    FinalizeContextClose,
    ReopenContext,
    RequestContextClose,
)
from perdura.kernel.context.lifecycle_rows import finalize_close, reopen, request_close
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.resolution import (
    BuiltContext,
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)


class StopListening(Exception):
    pass


class Ports:
    def __init__(
        self,
        *,
        fail_close: bool = False,
        fail_open: ContextId | None = None,
        stale_configuration: ContextId | None = None,
    ):
        self.fail_release: set[ContextId] = set()
        self.fail_driver: set[ContextId] = set()
        # A closing Context here waits until each named Context is CLOSED.
        self.waits_for: dict[ContextId, frozenset[ContextId]] = {}
        # Contexts whose code has not settled.
        self.running_code: set[ContextId] = set()
        # Contexts with nothing to do, and what keeps one of them open.
        self.resting: set[ContextId] = set()
        # Finished child Agents, whose close is requested when they are asked.
        self.over: set[ContextId] = set()
        # How often each Context's rows, or its owner, are refused at first.
        self.refused_reads: dict[ContextId, int] = {}
        self.refused_openings: dict[ContextId, int] = {}
        self.with_process: set[ContextId] = set()
        self.with_session: set[ContextId] = set()
        self.with_command: set[ContextId] = set()
        self.fail_close = fail_close
        self.wait_for_cancel = False
        self.listening = Event()
        self.contexts_serving = Event()
        self.transport_open_entered = Event()
        self.owner_joined = Event()
        self.closed = Event()
        self.hold_transport_open: ContextId | None = None
        self.join_on_release: ContextId | None = None
        self.pending_wake: Event | None = None
        self._wake_delivered = False
        # The Contexts the pending wake names; none names the Instance.
        self.wake_names: frozenset[ContextId] = frozenset()
        self.fail_open = fail_open
        self.stale_configuration = stale_configuration
        self.events: list[tuple[str, ContextId | None]] = []
        self.diagnostics: list[RuntimeDiagnosticDraft] = []
        self.states: dict[ContextId, ContextNow] = {}
        entries = []
        for raw in ("root", "broken", "healthy"):
            owner = ContextId(raw)
            parent = None if raw == "root" else ContextId("root")
            record = ContextRecord(
                context_id=owner,
                parent_context_id=parent,
                layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
                title=raw,
                instructions="",
                opened_message_id=MessageId(f"open-{raw}"),
            )
            self.states[owner] = ContextNow(position=LogPosition(0), record=record)
            entries.append(
                ContextDirectoryEntry(
                    intent=ContextProvisioningIntent(
                        context_id=owner,
                        parent_context_id=parent,
                        layer=AgentRole.PERSONAL
                        if parent is None
                        else AgentRole.WORKSPACE,
                        operation_id=OperationId(f"provision-{raw}"),
                        title=raw,
                        instructions="",
                        initial_responsible=responsible_descriptor(owner),
                        parent_endpoint=None
                        if parent is None
                        else responsible_descriptor(parent),
                        initial_declarations=ContextDeclarations(),
                    ),
                    provisioning_message_id=MessageId(f"provisioned-{raw}"),
                    phase=ContextProvisioningPhase.READY,
                    opened_message_id=MessageId(f"open-{raw}"),
                )
            )
        self.instance = instance_rows(
            settings=InstanceSettingsState(),
            contexts=ContextDirectory(
                personal_context_id=ContextId("root"), entries=tuple(entries)
            ),
        )

    async def require_context_access(self, context_id: ContextId) -> None:
        await ContextRuntimeQueries(
            self,
            coordinator=ContextAdmissionCoordinator(),
            defaults=ExecutionSettings(),
            materializer=self,
        ).require_context_access(context_id)

    def subscribe(self) -> "Ports":
        self.events.append(("subscribe", None))
        return self

    async def receive(self) -> ContextChanges:
        if self.wait_for_cancel:
            self.listening.set()
            await sleep_forever()
        if self.pending_wake is not None and not self._wake_delivered:
            self._wake_delivered = True
            await self.pending_wake.wait()
            return ContextChanges(self.wake_names, unscoped=not self.wake_names)
        if self.pending_wake is not None:
            await self.closed.wait()
        else:
            # Normal fixture shutdown follows catchup. The explicit failure
            # test overrides receive to fail while an open is still pending.
            await self.contexts_serving.wait()
        raise StopListening()

    async def aclose(self) -> None:
        self.events.append(("unsubscribe", None))
        if self.fail_close:
            raise OSError("Subscription close failed")

    async def open_again(self, context_id: ContextId) -> ContextOwnerFailure | None:
        if not self.refused_openings.get(context_id):
            return None
        self.refused_openings[context_id] -= 1
        return ContextOwnerFailure.DISK_FULL

    async def now(self, owner: ContextId) -> ContextNow:
        self.events.append(("now", owner))
        if self.refused_reads.get(owner):
            self.refused_reads[owner] -= 1
            raise OSError(errno.EMFILE, "Too many open files")
        return self.states[owner]

    async def read(self, context_id: ContextId, question: object) -> bool:
        del question
        return context_id in self.running_code

    async def rests(self, context_id: ContextId) -> ContextRest:
        self.events.append(("judged", context_id))
        if context_id in self.over:
            self.over.discard(context_id)
            self.states[context_id] = lifecycle_edit(
                self.states[context_id], RequestContextClose
            )
            return ContextRest.CLOSES
        return ContextRest.RESTS if context_id in self.resting else ContextRest.BUSY

    def materialized_runtimes(
        self, context_id: ContextId
    ) -> tuple[ContextResidencyView, ...]:
        del context_id
        return (self,)

    def holds_sessions(self, context_id: ContextId) -> bool:
        return context_id in self.with_session

    async def release_owner(self, context_id: ContextId) -> bool:
        self.events.append(("owner-release", context_id))
        return context_id not in self.with_command

    async def read_configuration(self, state: ContextNow) -> ResolvedContext:
        if state.record.context_id == self.stale_configuration:
            self.stale_configuration = None
            self.states[state.record.context_id] = replace(
                self.states[state.record.context_id], position=LogPosition(1)
            )
            raise ContextCommandRefused("Context changed while reading configuration")
        nodes = (
            (state.record,)
            if state.record.parent_context_id is None
            else (self.states[ContextId("root")].record, state.record)
        )
        return resolve_context(ContextLineage(nodes=nodes))

    async def prepare_configuration(
        self, configuration: ResolvedContext
    ) -> BuiltContext:
        self.events.append(("prepare", configuration.lineage[-1].context_id))
        return BuiltContext(configuration)

    async def release_views(self, context_id: ContextId) -> None:
        self.events.append(("views-release", context_id))

    def runtime_for(self, configuration: ResolvedContext) -> ContextResidencyView:
        del configuration
        return self

    @property
    def driver_registry(self) -> "Ports":
        return self

    async def open_context(self, context_id: ContextId) -> None:
        self.events.append(("driver-open", context_id))
        if context_id == self.fail_open:
            raise RuntimeError("Provider startup failed")

    async def release_context(self, context_id: ContextId) -> None:
        self.events.append(("driver-release", context_id))
        if context_id == self.join_on_release:
            self.owner_joined.set()
        if context_id in self.fail_driver:
            raise RuntimeError("driver release failed")

    async def ensure(self, configuration: ResolvedContext) -> object:
        self.events.append(("memory", configuration.lineage[-1].context_id))
        return None

    async def open(self, *, context_id: ContextId, state: object) -> None:
        self.events.append(("transport-open", context_id))
        if context_id != self.hold_transport_open:
            return
        self.hold_transport_open = None
        self.transport_open_entered.set()
        await self.owner_joined.wait()

    async def release(self, owner: ContextId) -> None:
        self.events.append(("transport-release", owner))
        if owner in self.fail_release:
            raise OSError("Transport close failed")

    async def start(self, owner: ContextId) -> None:
        self.events.append(("observer-start", owner))
        if all(
            item == self.fail_open or ("observer-start", item) in self.events
            for item in self.states
        ):
            self.contexts_serving.set()

    async def stop(self, owner: ContextId) -> None:
        self.events.append(("observer-stop", owner))

    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None:
        self.diagnostics.append(diagnostic)

    async def begin_settlement(self, context_id: ContextId) -> None:
        self.events.append(("begin-settlement", context_id))

    async def descendants_closed(self, context_id: ContextId) -> bool:
        return all(
            self.states[item].record.lifecycle is ContextLifecycle.CLOSED
            for item in self.waits_for.get(context_id, ())
        )

    async def reclaim_cache(self) -> None:
        self.events.append(("reclaim", None))

    async def evict_environment(self, context_id: ContextId, still_closed) -> bool:
        if not await still_closed():
            return False
        self.events.append(("evict-environment", context_id))
        return True

    async def release_creator(self, context_id: ContextId) -> None:
        del context_id

    async def finalize(self, context_id: ContextId, expected_revision: int) -> None:
        self.events.append(("finalize", context_id))
        self.states[context_id] = lifecycle_edit(
            self.states[context_id], FinalizeContextClose
        )
        self.closed.set()

    def coordinator(
        self,
        *,
        stop_clock: ShutdownClock | None = None,
        cleanup_timeout_seconds: float = 1,
        rest_seconds: float = 3600,
    ) -> ContextResidencyCoordinator:
        return ContextResidencyCoordinator(
            instance=lambda: self.instance,
            contexts=self,
            configurations=self,
            memory=MemoryPorts(self),
            transports=self,
            observers=self,
            closing=self,
            rests=self.rests,
            release_owner=self.release_owner,
            holds_process=self.with_process.__contains__,
            rest_seconds=rest_seconds,
            reclaim_cache=self.reclaim_cache,
            evict_environment=self.evict_environment,
            subscribe=self.subscribe,
            diagnostics=self,
            cleanup_timeout_seconds=cleanup_timeout_seconds,
            stop_clock=stop_clock,
        )


class MemoryPorts:
    def __init__(self, ports: Ports):
        self.ports = ports

    async def ensure(self, configuration: ResolvedContext) -> object:
        return await self.ports.ensure(configuration)

    async def release_context(self, context_id: ContextId) -> None:
        self.ports.events.append(("memory-release", context_id))


def lifecycle_edit(
    state: ContextNow, model, *, ancestors: tuple[ContextRecord, ...] = ()
) -> ContextNow:
    """Who the Context is once the product's lifecycle Command decided on it."""

    lineage = (
        {"lineage": ContextLineage(nodes=(*ancestors, state.record))}
        if model is ReopenContext
        else {}
    )
    request = model(
        context_id=state.record.context_id,
        expected_revision=state.record.revision,
        message_id=MessageId(f"{model.__name__}-{state.record.context_id}"),
        occurred_at=OccurredAt(1),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test.lifecycle"),
        ),
        **lineage,
    )
    held = HeldContext(state.record)
    decide = {
        RequestContextClose: request_close,
        FinalizeContextClose: finalize_close,
        ReopenContext: reopen,
    }[model]
    held.write(lambda tx: decide(tx, request))
    return replace(state, record=held.ask(context_now).record)


async def test_subscribe_precedes_catchup_and_each_driver_is_opened_once() -> None:
    ports = Ports()
    coordinator = ports.coordinator()
    with pytest.raises(StopListening):
        await coordinator.run()
    assert ports.events[0] == ("subscribe", None)
    for owner in ports.states:
        assert ports.events.count(("driver-open", owner)) == 1
        assert ports.events.count(("driver-release", owner)) == 1
        assert ports.events.index(("observer-stop", owner)) < ports.events.index(
            ("driver-release", owner)
        )
        assert ports.events.index(("driver-release", owner)) < ports.events.index(
            ("transport-release", owner)
        )


async def test_residency_refreshes_a_snapshot_changed_before_configuration_read() -> (
    None
):
    owner = ContextId("root")
    ports = Ports(stale_configuration=owner)
    with pytest.raises(StopListening):
        await ports.coordinator().run()

    assert ports.events.count(("now", owner)) >= 2
    assert ("driver-open", owner) in ports.events
    assert ("observer-start", owner) in ports.events
    assert ports.diagnostics == []


async def test_repeated_reconciliation_keeps_context_observers_running() -> None:
    ports = Ports()
    coordinator = ports.coordinator()

    await coordinator.reconcile()
    await coordinator.reconcile()

    for owner in ports.states:
        assert ports.events.count(("observer-start", owner)) == 1
        assert ("observer-stop", owner) not in ports.events


async def test_bad_provider_is_released_and_does_not_stop_sibling_context() -> None:
    ports = Ports(fail_open=ContextId("broken"))
    with pytest.raises(StopListening):
        await ports.coordinator().run()
    assert ("driver-release", ContextId("broken")) in ports.events
    assert ("observer-start", ContextId("healthy")) in ports.events
    assert ports.diagnostics[0].code is RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED
    assert ports.diagnostics[0].context_id == ContextId("broken")


async def test_a_read_that_lacked_descriptors_is_visited_again_without_an_advance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(context_residency, "TRY_AGAIN_SECONDS", 0.001)
    ports = Ports()
    owner = ContextId("broken")
    ports.refused_reads[owner] = 3
    with fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS), pytest.raises(StopListening):
        await ports.coordinator().run()
    assert ports.refused_reads[owner] == 0
    assert ("observer-start", owner) in ports.events
    # Stated once, however often it is asked.
    assert [item.context_id for item in ports.diagnostics] == [owner]


async def test_a_store_refused_for_now_is_opened_again_without_an_advance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(context_residency, "TRY_AGAIN_SECONDS", 0.001)
    ports = Ports()
    owner = ContextId("broken")
    ports.refused_openings[owner] = 3
    with fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS), pytest.raises(StopListening):
        await ports.coordinator().run()
    assert ("observer-start", owner) in ports.events
    # Its owner stated the failure already.
    assert ports.diagnostics == []


async def test_subscription_cleanup_failure_does_not_skip_context_cleanup() -> None:
    ports = Ports(fail_close=True)
    with pytest.raises(StopListening):
        await ports.coordinator().run()
    for owner in ports.states:
        assert ("observer-stop", owner) in ports.events
        assert ("transport-release", owner) in ports.events
        assert ("driver-release", owner) in ports.events
    assert ports.diagnostics[0].code is RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED


async def test_repeated_catchup_reuses_open_driver_views() -> None:
    ports = Ports()
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    await coordinator.reconcile()
    with pytest.raises(StopListening):
        await coordinator.run()
    for owner in ports.states:
        assert ports.events.count(("driver-open", owner)) == 1
        assert ports.events.count(("driver-release", owner)) == 1


async def test_host_cancellation_releases_every_open_context() -> None:
    ports = Ports(fail_close=True)
    ports.wait_for_cancel = True
    async with create_task_group() as tasks:
        tasks.start_soon(ports.coordinator().run)
        # The wake is received during reconciliation, so listening is set
        # before a Context is open. Cancel only after every observer serves.
        await ports.contexts_serving.wait()
        tasks.cancel_scope.cancel()
    for owner in ports.states:
        assert ("observer-stop", owner) in ports.events
        assert ("transport-release", owner) in ports.events
        assert ("driver-release", owner) in ports.events


async def test_close_during_held_transport_open_joins_owner_before_release() -> None:
    """Close joins the startup that blocks its own transport open.

    The open waits until driver release records the join. Without cancelling
    that wait, release cannot run and the Context cannot become closed.
    """

    ports = Ports()
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    owner = ContextId("healthy")
    ports.hold_transport_open = owner
    ports.join_on_release = owner
    ports.pending_wake = Event()
    ports.events.clear()

    async def drive() -> None:
        with pytest.raises(StopListening):
            await coordinator.run()

    with fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with create_task_group() as tasks:
            tasks.start_soon(drive)
            await ports.transport_open_entered.wait()
            ports.states[owner] = lifecycle_edit(
                ports.states[owner], RequestContextClose
            )
            ports.pending_wake.set()
            await ports.closed.wait()

    assert ports.states[owner].record.lifecycle is ContextLifecycle.CLOSED
    assert ports.events.count(("transport-open", owner)) == 1
    assert ports.events.count(("driver-release", owner)) == 1
    assert ports.events.count(("transport-release", owner)) == 1
    assert ports.events.index(("driver-release", owner)) < ports.events.index(
        ("transport-release", owner)
    )
    assert ports.events.index(("transport-release", owner)) < ports.events.index(
        ("finalize", owner)
    )
    assert ports.diagnostics == []


async def test_subscription_failure_unwinds_a_held_transport_open() -> None:
    """Losing close notifications cannot leave the residency owner stuck."""

    class FailedSubscriptionPorts(Ports):
        async def receive(self) -> ContextChanges:
            await self.transport_open_entered.wait()
            raise StopListening()

    ports = FailedSubscriptionPorts()
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    owner = ContextId("healthy")
    ports.hold_transport_open = owner
    ports.join_on_release = owner
    ports.events.clear()

    with fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS), pytest.raises(StopListening):
        await coordinator.run()

    assert ports.owner_joined.is_set()
    assert ports.events.count(("driver-release", owner)) == 1
    assert ports.events.count(("transport-release", owner)) == 1
    assert ports.events.index(("driver-release", owner)) < ports.events.index(
        ("transport-release", owner)
    )
    assert ("unsubscribe", None) in ports.events


async def test_a_wake_while_an_open_context_owner_is_unavailable_keeps_residency_running() -> (
    None
):
    """A Context whose owner stops serving mid-open does not end residency.

    The wake that arrives while a transport open waits finds the Context's owner
    unavailable. Residency keeps listening, so the end it reports is the
    subscription's own, as it is for every other Context.
    """

    class UnavailableOwnerPorts(Ports):
        unavailable: ContextId | None = None

        async def now(self, owner: ContextId) -> ContextNow:
            if owner == self.unavailable:
                raise ContextRuntimeUnavailableError(owner)
            return await super().now(owner)

    ports = UnavailableOwnerPorts()
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    owner = ContextId("healthy")
    ports.hold_transport_open = owner
    ports.join_on_release = owner
    ports.pending_wake = Event()
    ports.events.clear()

    async def drive() -> None:
        with pytest.raises(StopListening):
            await coordinator.run()

    with fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with create_task_group() as tasks:
            tasks.start_soon(drive)
            await ports.transport_open_entered.wait()
            ports.unavailable = owner
            ports.pending_wake.set()
            ports.closed.set()


async def test_closed_parent_releases_open_child_transport_driver_and_observer() -> (
    None
):
    ports = Ports()
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    root = ContextId("root")
    state = ports.states[root]
    ports.states[root] = replace(
        state,
        record=state.record.model_copy(update={"lifecycle": ContextLifecycle.CLOSED}),
    )
    ports.events.clear()
    await coordinator.reconcile()
    for owner in ports.states:
        assert ("observer-stop", owner) in ports.events
        assert ("transport-release", owner) in ports.events
        assert ("driver-release", owner) in ports.events
        assert ("transport-open", owner) not in ports.events
        assert ("observer-start", owner) not in ports.events
    assert ports.states[ContextId("healthy")].record.lifecycle is ContextLifecycle.OPEN
    assert ports.diagnostics == []


async def test_own_closing_context_settles_releases_and_only_then_finalizes() -> None:
    ports = Ports()
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    owner = ContextId("healthy")
    ports.states[owner] = lifecycle_edit(ports.states[owner], RequestContextClose)
    ports.events.clear()
    await coordinator.reconcile()
    assert ports.states[owner].record.lifecycle is ContextLifecycle.CLOSED
    assert ports.events.index(("begin-settlement", owner)) < ports.events.index(
        ("observer-stop", owner)
    )
    assert ports.events.index(("memory-release", owner)) < ports.events.index(
        ("finalize", owner)
    )
    assert ports.events.index(("driver-release", owner)) < ports.events.index(
        ("finalize", owner)
    )


async def test_failed_release_keeps_closing_and_retries_the_actual_scope() -> None:
    ports = Ports()
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    owner = ContextId("healthy")
    ports.states[owner] = lifecycle_edit(ports.states[owner], RequestContextClose)
    ports.fail_release.add(owner)
    ports.events.clear()
    await coordinator.reconcile()
    assert ports.states[owner].record.lifecycle is ContextLifecycle.CLOSING
    assert ("finalize", owner) not in ports.events
    assert ("views-release", owner) in ports.events
    ports.fail_release.clear()
    await coordinator.reconcile()
    assert ports.states[owner].record.lifecycle is ContextLifecycle.CLOSED
    assert ports.events.count(("driver-release", owner)) == 2


async def test_a_failed_driver_release_keeps_the_view_until_it_settles() -> None:
    ports = Ports()
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    owner = ContextId("healthy")
    ports.states[owner] = lifecycle_edit(ports.states[owner], RequestContextClose)
    ports.fail_driver.add(owner)
    ports.events.clear()
    await coordinator.reconcile()

    assert ports.states[owner].record.lifecycle is ContextLifecycle.CLOSING
    assert ("finalize", owner) not in ports.events
    assert ("views-release", owner) not in ports.events
    assert ("observer-stop", owner) in ports.events
    assert ("transport-release", owner) in ports.events
    assert ("memory-release", owner) in ports.events
    assert ports.events.count(("driver-release", owner)) == 1
    ports.fail_driver.clear()
    await coordinator.reconcile()

    assert ports.states[owner].record.lifecycle is ContextLifecycle.CLOSED
    assert ports.events.count(("driver-release", owner)) == 2
    assert ports.events.index(("views-release", owner)) < ports.events.index(
        ("finalize", owner)
    )


async def test_unsettled_code_prevents_resource_release_and_finalization() -> None:
    ports = Ports()
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    owner = ContextId("healthy")
    ports.states[owner] = lifecycle_edit(ports.states[owner], RequestContextClose)
    ports.running_code.add(owner)
    ports.events.clear()
    await coordinator.reconcile()
    assert ports.states[owner].record.lifecycle is ContextLifecycle.CLOSING
    assert ("begin-settlement", owner) in ports.events
    assert ("driver-release", owner) not in ports.events
    assert ("finalize", owner) not in ports.events


async def test_explicit_reopen_reacquires_residency_and_close_releases_it_again() -> (
    None
):
    ports = Ports()
    coordinator = ports.coordinator()
    owner = ContextId("healthy")
    await coordinator.reconcile()
    ports.states[owner] = lifecycle_edit(ports.states[owner], RequestContextClose)
    await coordinator.reconcile()
    assert ports.states[owner].record.lifecycle is ContextLifecycle.CLOSED
    assert ports.events.count(("driver-release", owner)) == 1
    ports.states[owner] = lifecycle_edit(
        ports.states[owner],
        ReopenContext,
        ancestors=(ports.states[ContextId("root")].record,),
    )
    await coordinator.reconcile()
    await coordinator.reconcile()
    assert ports.events.count(("driver-open", owner)) == 2
    ports.states[owner] = lifecycle_edit(ports.states[owner], RequestContextClose)
    await coordinator.reconcile()
    assert ports.events.count(("driver-open", owner)) == 2
    assert ports.events.count(("driver-release", owner)) == 2
    for sibling in (ContextId("root"), ContextId("broken")):
        assert ports.events.count(("driver-open", sibling)) == 1
        assert ports.states[sibling].record.lifecycle is ContextLifecycle.OPEN


def _visited(ports: Ports) -> set[ContextId | None]:
    # One visit reads the state of a Context more than once, and prepares it once.
    return {owner for event, owner in ports.events if event == "prepare"}


async def test_a_closed_context_is_judged_without_opening_its_owner() -> None:
    ports = Ports()
    owner = ContextId("healthy")
    closing = lifecycle_edit(ports.states[owner], RequestContextClose)
    ports.states[owner] = lifecycle_edit(closing, FinalizeContextClose)
    await ports.coordinator().reconcile()

    assert ("judged", owner) not in ports.events
    assert ("driver-open", owner) not in ports.events
    assert ("evict-environment", owner) in ports.events
    assert ("observer-start", ContextId("broken")) in ports.events


async def test_an_advance_visits_the_context_it_names_and_no_other() -> None:
    ports = Ports()
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    # Personal is every Context's ancestor: a message to it changes no record.
    for owner in ports.states:
        ports.events.clear()
        await coordinator.reconcile(frozenset({owner}))
        assert _visited(ports) == {owner}


async def test_a_changed_record_visits_the_descendants_that_read_it() -> None:
    ports = Ports()
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    root = ContextId("root")
    record = ports.states[root].record
    ports.states[root] = replace(
        ports.states[root],
        record=record.model_copy(update={"revision": record.revision + 1}),
    )
    ports.events.clear()
    await coordinator.reconcile(frozenset({root}))
    assert _visited(ports) == set(ports.states)


async def test_a_context_that_failed_to_open_is_visited_at_every_advance() -> None:
    broken = ContextId("broken")
    ports = Ports(fail_open=broken)
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    ports.fail_open = None
    ports.events.clear()
    await coordinator.reconcile(frozenset({ContextId("healthy")}))
    assert ("observer-start", broken) in ports.events
    ports.events.clear()
    await coordinator.reconcile(frozenset({ContextId("healthy")}))
    assert _visited(ports) == {ContextId("healthy")}


async def test_a_closing_context_is_visited_at_every_advance_until_it_closes() -> None:
    ports = Ports()
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    owner = ContextId("healthy")
    ports.states[owner] = lifecycle_edit(ports.states[owner], RequestContextClose)
    ports.fail_release.add(owner)
    await coordinator.reconcile(frozenset({owner}))
    assert ports.states[owner].record.lifecycle is ContextLifecycle.CLOSING
    ports.fail_release.clear()
    await coordinator.reconcile(frozenset({ContextId("root")}))
    assert ports.states[owner].record.lifecycle is ContextLifecycle.CLOSED


async def test_a_waiting_parent_closes_at_the_advance_of_its_last_child() -> None:
    ports = Ports()
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    root = ContextId("root")
    children = (ContextId("broken"), ContextId("healthy"))
    ports.waits_for[root] = frozenset(children)
    ports.states[root] = lifecycle_edit(ports.states[root], RequestContextClose)
    await coordinator.reconcile(frozenset({root}))
    for child in children:
        assert ports.states[root].record.lifecycle is ContextLifecycle.CLOSING
        closing = lifecycle_edit(ports.states[child], RequestContextClose)
        ports.states[child] = lifecycle_edit(closing, FinalizeContextClose)
        await coordinator.reconcile(frozenset({child}))
    assert ports.states[root].record.lifecycle is ContextLifecycle.CLOSED


async def test_an_open_child_agent_is_asked_at_every_advance_until_it_closes() -> None:
    ports = Ports()
    child = ContextId("healthy")
    entries = tuple(
        entry.model_copy(
            update={
                "intent": entry.intent.model_copy(update={"layer": AgentRole.CHILD})
            }
        )
        if entry.intent.context_id == child
        else entry
        for entry in ports.instance.contexts.entries
    )
    ports.instance = with_views(
        ports.instance,
        contexts=ports.instance.contexts.model_copy(update={"entries": entries}),
    )
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    ports.events.clear()
    await coordinator.reconcile(frozenset({ContextId("root")}))
    assert _visited(ports) == {ContextId("root"), child}
    # Over at last, it closes with everything it had open, and its environment
    # is given back.
    ports.over.add(child)
    ports.events.clear()
    await coordinator.reconcile(frozenset({ContextId("root")}))
    assert ports.states[child].record.lifecycle is ContextLifecycle.CLOSED
    assert ("driver-release", child) in ports.events
    await coordinator.reconcile(frozenset({child}))
    assert ("evict-environment", child) in ports.events
    # A message restored it: it is asked and served again.
    ports.states[child] = lifecycle_edit(
        ports.states[child],
        ReopenContext,
        ancestors=(ports.states[ContextId("root")].record,),
    )
    ports.events.clear()
    await coordinator.reconcile(frozenset({child}))
    assert ("observer-start", child) in ports.events


async def test_a_child_that_is_over_at_a_host_start_opens_nothing() -> None:
    ports = Ports()
    child = ContextId("healthy")
    ports.over.add(child)
    await ports.coordinator().reconcile()
    assert ports.states[child].record.lifecycle is ContextLifecycle.CLOSED
    assert ("driver-open", child) not in ports.events
    assert ("observer-start", child) not in ports.events


@pytest.mark.parametrize("names", [frozenset(), frozenset({ContextId("healthy")})])
async def test_a_wake_during_a_pass_is_reconciled_after_it(
    names: frozenset[ContextId],
) -> None:
    """A wake the pass consumed is due next; one that names none concerns all."""

    ports = Ports()
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    held = ContextId("broken")
    ports.hold_transport_open = held
    ports.wake_names = names
    ports.pending_wake = Event()
    ports.events.clear()

    async def drive() -> None:
        with pytest.raises(StopListening):
            await coordinator.run()

    with fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with create_task_group() as tasks:
            tasks.start_soon(drive)
            await ports.transport_open_entered.wait()
            ports.pending_wake.set()
            await checkpoint()
            ports.owner_joined.set()
            due = names or frozenset(ports.states)
            while any(ports.events.count(("prepare", owner)) < 2 for owner in due):
                await checkpoint()
            ports.closed.set()
    for owner in ports.states:
        assert ports.events.count(("prepare", owner)) == (2 if owner in due else 1)


class _ControlledMonotonic:
    """Host-stop timestamps the test can move without waiting out the phase."""

    def __init__(self) -> None:
        self.now = 10_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def _held_until_abandoned(ports: Ports, context_id: ContextId) -> None:
    """Block until the residency coordinator abandons this release."""

    try:
        await sleep_forever()
    except get_cancelled_exc_class():
        ports.events.append(("observer-abandoned", context_id))
        raise


async def test_ordinary_close_does_not_spend_the_later_host_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A close while the Host is serving keeps its own budget.

    The shared unwind phase starts when stop is requested. An earlier close
    must not leave the next close, or that later stop, with no time.
    """

    allowance = 0.25
    clock_time = _ControlledMonotonic()
    monkeypatch.setattr("perdura.bootstrap.application_host.monotonic", clock_time)
    ports = Ports()
    clock = ShutdownClock()
    coordinator = ports.coordinator(stop_clock=clock, cleanup_timeout_seconds=allowance)
    await coordinator.reconcile()
    blocking: set[ContextId] = set()

    async def stop(context_id: ContextId) -> None:
        ports.events.append(("observer-stop", context_id))
        if context_id in blocking:
            await _held_until_abandoned(ports, context_id)

    monkeypatch.setattr(ports, "stop", stop)
    healthy = ContextId("healthy")
    ports.states[healthy] = lifecycle_edit(ports.states[healthy], RequestContextClose)
    await coordinator.reconcile()
    assert ports.states[healthy].record.lifecycle is ContextLifecycle.CLOSED
    assert ports.events.count(("observer-stop", healthy)) == 1

    clock_time.advance(HOST_STOP_CONTEXT_UNWIND_CEILING_SECONDS + 1)
    broken = ContextId("broken")
    blocking.add(broken)
    ports.states[broken] = lifecycle_edit(ports.states[broken], RequestContextClose)
    with fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await coordinator.reconcile()
    assert ports.events.count(("observer-abandoned", broken)) == 1
    assert ports.events.count(("memory-release", broken)) == 1
    assert ports.events.count(("driver-release", broken)) == 1

    blocking.clear()
    blocking.add(ContextId("root"))
    clock.mark()
    root = ContextId("root")
    ports.states[root] = lifecycle_edit(ports.states[root], RequestContextClose)
    with fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await coordinator.reconcile()
    assert ports.events.count(("observer-abandoned", root)) == 1
    assert ports.events.count(("memory-release", root)) == 1
    assert ports.events.count(("driver-release", root)) == 1


async def test_staggered_context_closes_share_one_stop_allowance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Several Context releases spend one allowance, not a fresh one each.

    Closes run one after another. The first observer blocks until the stop
    clock abandons it, which spends the allowance. Each later observer needs
    one scheduler turn: with a fresh budget per Context it would finish, while
    on the shared, spent allowance it is abandoned at that turn. Memory,
    transport and driver release still run after the allowance is used up.
    """

    owners = (ContextId("root"), ContextId("broken"), ContextId("healthy"))
    allowance = 0.35
    ports = Ports()
    clock = ShutdownClock()
    coordinator = ports.coordinator(stop_clock=clock, cleanup_timeout_seconds=allowance)
    await coordinator.reconcile()

    async def stop(context_id: ContextId) -> None:
        first = not any(name == "observer-stop" for name, _ in ports.events)
        ports.events.append(("observer-stop", context_id))
        if first:
            await _held_until_abandoned(ports, context_id)
            return
        try:
            await checkpoint()
        except get_cancelled_exc_class():
            ports.events.append(("observer-abandoned", context_id))
            raise
        ports.events.append(("observer-finished", context_id))

    monkeypatch.setattr(ports, "stop", stop)
    for owner in owners:
        ports.states[owner] = lifecycle_edit(ports.states[owner], RequestContextClose)
    clock.mark()
    with fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await coordinator.reconcile()
    assert not any(name == "observer-finished" for name, _ in ports.events)
    for owner in owners:
        assert ports.events.count(("observer-stop", owner)) == 1
        assert ports.events.count(("observer-abandoned", owner)) == 1
        assert ports.events.count(("transport-release", owner)) == 1
        assert ports.events.count(("memory-release", owner)) == 1
        assert ports.events.count(("driver-release", owner)) == 1
        assert ("finalize", owner) not in ports.events


async def test_failed_observer_stop_keeps_its_dependencies_and_close_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ports = Ports()
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    owner = ContextId("healthy")
    ports.states[owner] = lifecycle_edit(ports.states[owner], RequestContextClose)
    original_stop = ports.stop

    async def stop(context_id: ContextId) -> None:
        if context_id == owner:
            raise TimeoutError("Observer still owns a view")
        await original_stop(context_id)

    monkeypatch.setattr(ports, "stop", stop)
    ports.events.clear()
    await coordinator.reconcile()
    assert ports.states[owner].record.lifecycle is ContextLifecycle.CLOSING
    dependency_releases = {
        kind
        for kind, context_id in ports.events
        if context_id == owner and kind.endswith("-release")
    }
    assert "transport-release" in dependency_releases
    assert "memory-release" in dependency_releases
    assert "driver-release" in dependency_releases
    assert "views-release" not in dependency_releases
    assert ("finalize", owner) not in ports.events
    assert ports.diagnostics[-1].context_id == owner
    monkeypatch.setattr(ports, "stop", original_stop)
    await coordinator.reconcile()
    assert ports.states[owner].record.lifecycle is ContextLifecycle.CLOSED
    assert ports.events.index(("views-release", owner)) < ports.events.index(
        ("finalize", owner)
    )


class QuietPorts(Ports):
    """Ports on which nothing more advances, unless the test says so."""

    def __init__(self) -> None:
        super().__init__()
        self.wait_for_cancel = True
        self.closed_owner = Event()

    async def release_owner(self, context_id: ContextId) -> bool:
        released = await super().release_owner(context_id)
        self.closed_owner.set()
        return released


async def test_a_close_whose_cleanup_outlasts_its_time_ends_without_an_advance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(context_residency, "TRY_AGAIN_SECONDS", 0.001)
    ports = QuietPorts()
    owner = ContextId("healthy")
    ports.states[owner] = lifecycle_edit(ports.states[owner], RequestContextClose)
    stops: list[ContextId] = []

    async def stop(context_id: ContextId) -> None:
        stops.append(context_id)
        if len(stops) <= 3:
            await sleep_forever()

    monkeypatch.setattr(ports, "stop", stop)
    async with create_task_group() as running:
        running.start_soon(ports.coordinator(cleanup_timeout_seconds=0.01).run)
        with fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await ports.closed.wait()
        running.cancel_scope.cancel()

    assert ports.states[owner].record.lifecycle is ContextLifecycle.CLOSED
    # Stated once, however often it is tried.
    assert len([item for item in ports.diagnostics if item.context_id == owner]) == 1


async def test_a_resting_context_opens_at_the_advance_that_ends_its_rest() -> None:
    owner = ContextId("healthy")
    ports = Ports()
    ports.resting.add(owner)
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    assert ("driver-open", owner) not in ports.events
    assert ("observer-start", owner) not in ports.events
    assert ("observer-start", ContextId("broken")) in ports.events
    ports.events.clear()
    await coordinator.reconcile(frozenset({ContextId("root")}))
    assert _visited(ports) == {ContextId("root")}
    # An advance that leaves it nothing to do does not open it either.
    await coordinator.reconcile(frozenset({owner}))
    assert ("driver-open", owner) not in ports.events
    ports.resting.clear()
    await coordinator.reconcile(frozenset({owner}))
    assert ports.events.count(("observer-start", owner)) == 1


async def test_a_context_that_rested_long_enough_closes_and_can_open_again() -> None:
    owner = ContextId("healthy")
    ports = QuietPorts()
    coordinator = ports.coordinator(rest_seconds=0.01)
    async with create_task_group() as tasks:
        tasks.start_soon(coordinator.run)
        with fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await ports.contexts_serving.wait()
            ports.resting.add(owner)
            await ports.closed_owner.wait()
        tasks.cancel_scope.cancel()
    released = [item for item in ports.events if item[0] == "owner-release"]
    assert released == [("owner-release", owner)]
    end = ports.events.index(released[0])
    for step in ("observer-stop", "driver-release", "transport-release"):
        assert ports.events.index((step, owner)) < end
    assert ports.diagnostics == []
    ports.resting.clear()
    ports.events.clear()
    await coordinator.reconcile(frozenset({owner}))
    assert ("driver-open", owner) in ports.events
    assert ("observer-start", owner) in ports.events


@pytest.mark.parametrize("kept", ["with_process", "with_session"])
async def test_what_only_a_process_keeps_leaves_a_resting_context_open(
    kept: str,
) -> None:
    owner = ContextId("healthy")
    ports = QuietPorts()
    coordinator = ports.coordinator(rest_seconds=0.01)
    async with create_task_group() as tasks:
        tasks.start_soon(coordinator.run)
        with fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await ports.contexts_serving.wait()
            getattr(ports, kept).add(owner)
            # The other one closes, so this one was asked in the same round.
            ports.resting.update({owner, ContextId("broken")})
            await ports.closed_owner.wait()
            assert ("owner-release", owner) not in ports.events
            assert ("observer-stop", owner) not in ports.events
            ports.closed_owner = Event()
            getattr(ports, kept).clear()
            await ports.closed_owner.wait()
        tasks.cancel_scope.cancel()
    assert ("owner-release", owner) in ports.events


async def test_an_owner_with_a_command_is_closed_at_the_next_rest() -> None:
    owner = ContextId("healthy")
    ports = QuietPorts()
    ports.resting.add(owner)
    ports.with_command.add(owner)
    coordinator = ports.coordinator(rest_seconds=0.01)
    async with create_task_group() as tasks:
        tasks.start_soon(coordinator.run)
        with fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await ports.closed_owner.wait()
            ports.closed_owner = Event()
            ports.with_command.clear()
            await ports.closed_owner.wait()
        tasks.cancel_scope.cancel()
    assert ports.events.count(("owner-release", owner)) == 2
