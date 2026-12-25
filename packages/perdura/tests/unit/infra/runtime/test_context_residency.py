"""Host residency starts from canonical directory state and releases every owner."""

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
    bind_responsible,
    read_responsible,
    responsible_descriptor,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.bootstrap.application_host import ShutdownClock
from perdura.infra.runtime.context_residency import (
    ContextResidencyCoordinator,
    ContextResidencyView,
)
from perdura.infra.runtime.stop_budget import HOST_STOP_CONTEXT_UNWIND_CEILING_SECONDS
from perdura.kernel.actor.log_advance import ContextChanges
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.lifecycle_commands import (
    FinalizeContextClose,
    ReopenContext,
    RequestContextClose,
    lifecycle_command_definitions,
    lifecycle_message_definitions,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import (
    BuiltContext,
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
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
        self.states: dict[ContextId, ContextState] = {}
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
            self.states[owner] = ContextState(
                record=record,
            )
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
        self.instance = InstanceState(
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

    async def current(self, owner: ContextId) -> ContextState:
        return (await self.snapshot(owner)).current_view()

    async def snapshot(self, owner: ContextId) -> ContextState:
        self.events.append(("snapshot", owner))
        return self.states[owner]

    async def read_startup_lifecycle(self, owner: ContextId) -> ContextLifecycle:
        self.events.append(("lifecycle", owner))
        return self.states[owner].record.lifecycle

    async def read_configuration(self, state: ContextState) -> ResolvedContext:
        if state.record.context_id == self.stale_configuration:
            self.stale_configuration = None
            self.states[state.record.context_id] = self.states[
                state.record.context_id
            ].model_copy(update={"log_position": LogPosition(1)})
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

    async def reclaim_workspace(self, context_id: ContextId) -> bool:
        return False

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
    ) -> ContextResidencyCoordinator:
        return ContextResidencyCoordinator(
            instance=lambda: self.instance,
            contexts=self,
            configurations=self,
            memory=MemoryPorts(self),
            transports=self,
            observers=self,
            closing=self,
            reclaim_workspace=self.reclaim_workspace,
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
    state: ContextState, model, *, ancestors: tuple[ContextRecord, ...] = ()
) -> ContextState:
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
    definition = next(
        item for item in lifecycle_command_definitions() if item.input_model is model
    )
    (fact,) = definition.decision(request, state)
    message = next(
        item for item in lifecycle_message_definitions() if item.name == fact.meta.name
    )
    updated = message.reducer(state, fact)
    assert isinstance(updated, ContextState)
    return updated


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

    assert ports.events.count(("snapshot", owner)) >= 2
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

        async def snapshot(self, owner: ContextId) -> ContextState:
            if owner == self.unavailable:
                raise ContextRuntimeUnavailableError(owner)
            return await super().snapshot(owner)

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
    ports.states[root] = state.model_copy(
        update={
            "record": state.record.model_copy(
                update={"lifecycle": ContextLifecycle.CLOSED}
            )
        }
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


async def test_unsettled_run_prevents_resource_release_and_finalization() -> None:
    ports = Ports()
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    owner = ContextId("healthy")
    initial = bind_responsible(ports.states[owner])
    lineage = ContextLineage(
        nodes=(ports.states[ContextId("root")].record, initial.record)
    )
    admitted = admit_run(
        initial,
        RunInvocation(
            context_id=owner, run_id=RunId("one"), operation_id=OperationId("admit")
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(initial),
        system_recovery_ceiling=3,
    )
    ports.states[owner] = lifecycle_edit(admitted, RequestContextClose)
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
    return {owner for event, owner in ports.events if event == "lifecycle"}


async def test_a_closed_context_is_judged_without_opening_its_owner() -> None:
    ports = Ports()
    owner = ContextId("healthy")
    closing = lifecycle_edit(ports.states[owner], RequestContextClose)
    ports.states[owner] = lifecycle_edit(closing, FinalizeContextClose)
    await ports.coordinator().reconcile()

    assert ("snapshot", owner) not in ports.events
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
    ports.states[root] = ports.states[root].model_copy(
        update={"record": record.model_copy(update={"revision": record.revision + 1})}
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


async def test_an_open_child_agent_is_asked_for_reclaim_at_every_advance() -> None:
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
    ports.instance = ports.instance.model_copy(
        update={
            "contexts": ports.instance.contexts.model_copy(update={"entries": entries})
        }
    )
    coordinator = ports.coordinator()
    await coordinator.reconcile()
    ports.events.clear()
    await coordinator.reconcile(frozenset({ContextId("root")}))
    assert _visited(ports) == {ContextId("root"), child}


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
            while any(ports.events.count(("lifecycle", owner)) < 2 for owner in due):
                await checkpoint()
            ports.closed.set()
    for owner in ports.states:
        assert ports.events.count(("lifecycle", owner)) == (2 if owner in due else 1)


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
