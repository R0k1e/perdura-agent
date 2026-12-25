"""File-event reconciliation cost follows active Context/Run subscriptions."""

from __future__ import annotations

import os
import select
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path

import anyio
import pytest
from anyio.lowlevel import checkpoint
from helpers.file_watch_authority import (
    file_watch_authority,
    prepared_host_watch_source,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.work_counters import count_path_calls
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    RECORD_EXTERNAL_EVENT_FIRE,
    EventSubscription,
    EventSubscriptionOrigin,
    FileChangeKind,
    FileEventSource,
    FileEventValue,
    RecordExternalEventFire,
    SubscriptionId,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.runtime.event_source_binding import (
    EventSourceBindingRuntime,
)
from perdura.infra.runtime.native_notification import (
    NativeNotificationHint,
    NativeNotificationRoot,
    NativeNotifications,
)
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SUBSCRIPTION_REGISTERED,
)
from perdura.kernel.context.events.models import (
    EventFired,
    EventState,
    EventSubscriptionRegistered,
)
from perdura.kernel.context.events.source_failure import (
    RECORD_SOURCE_FAILURE,
    RecordSourceFailure,
    SourceHandling,
)
from perdura.kernel.context.filesystem import ContextFilesystemRoots
from perdura.kernel.context.lifecycle_commands import (
    CONTEXT_REOPENED,
    ContextReopened,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.instance.webhooks import InstanceWebhookState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import MessageLogPage
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunInvocation, RunRecord
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
)
from watchfiles import Change

_KERNEL_NOTIFICATIONS = hasattr(select, "kqueue")
_CONTEXT = ContextId("context-reconcile-work")


class _Runtime:
    """The binding's runtime port over one replaceable Context state."""

    def __init__(self, root: Path, state: ContextState) -> None:
        self.root = root
        self.state = state
        self.submitted: list[Command] = []
        # The registration Messages the Context log holds, in log order. What
        # the first state holds registered after any file already written.
        self.registered: list[tuple[MessageId, float]] = [
            (record.registered_message_id, time.time() + 1.0)
            for record in state.events.subscriptions
        ]
        # Registrations the log already holds that the state a binding was last
        # shown does not yet list.
        self.logged: dict[MessageId, EventSubscription] = {}
        # When the person last reopened the archived Context, if they did.
        self.reopened_at: float | None = None
        # Every fire the log holds, whatever a test takes from `submitted`.
        self.fired: list[RecordExternalEventFire] = []

    async def read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage:
        del context_id
        if name == CONTEXT_REOPENED and self.reopened_at is not None and after == 0:
            return (
                (
                    LogPosition(1),
                    SchemaVersion(1),
                    Message(
                        meta=MessageMeta(
                            id=MessageId("reopened"),
                            name=CONTEXT_REOPENED,
                            source=RuntimeMessageSource(
                                kind=MessageSourceKind.RUNTIME,
                                content_authority=MessageAuthority.RUNTIME,
                                component_id=RuntimeComponentId("test:reopening"),
                            ),
                            at=OccurredAt(self.reopened_at),
                        ),
                        data=ContextReopened(context_id=_CONTEXT, expected_revision=1),
                    ),
                ),
            )
        if name == EVENT_FIRED:
            return tuple(
                (
                    LogPosition(position),
                    SchemaVersion(1),
                    Message(
                        meta=MessageMeta(
                            id=MessageId(f"fired-{position}"),
                            name=EVENT_FIRED,
                            source=RuntimeMessageSource(
                                kind=MessageSourceKind.RUNTIME,
                                content_authority=MessageAuthority.RUNTIME,
                                component_id=RuntimeComponentId("test:fires"),
                            ),
                            at=fire.occurred_at,
                        ),
                        data=EventFired(
                            subscription_id=fire.subscription_id, source=fire.source
                        ),
                    ),
                )
                for position, fire in enumerate(self.fired, start=1)
                if position > after
            )[:limit]
        if name != EVENT_SUBSCRIPTION_REGISTERED:
            return ()
        return tuple(
            (
                LogPosition(position),
                SchemaVersion(1),
                Message(
                    meta=MessageMeta(
                        id=message_id,
                        name=EVENT_SUBSCRIPTION_REGISTERED,
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("test:watch-registration"),
                        ),
                        at=OccurredAt(registered_at),
                    ),
                    data=EventSubscriptionRegistered(
                        subscription=self.logged.get(message_id)
                        or next(
                            record.subscription
                            for record in self.state.events.subscriptions
                            if record.registered_message_id == message_id
                        )
                    ),
                ),
            )
            for position, (message_id, registered_at) in enumerate(
                self.registered, start=1
            )
            if position > after
        )[:limit]

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        del context_id
        return self.state

    def filesystem_roots(
        self, context_id: ContextId, run_id: RunId | None
    ) -> ContextFilesystemRoots:
        del context_id
        workspace = (
            self.root / str(run_id) / "workdir"
            if run_id is not None
            else self.root / "workspace"
        )
        return ContextFilesystemRoots(
            workspace_namespace=FilesystemNamespace.HOST,
            workspace=workspace,
            shared=self.root / "shared",
        )

    def command_time(self) -> OccurredAt:
        return OccurredAt(time.time())

    def new_deadline(self) -> LocalDeadline:
        return create_local_deadline(30.0)

    @property
    def webhook_state(self) -> InstanceWebhookState:
        return InstanceWebhookState()

    async def submit_instance(self, command: Command) -> object:
        del command
        return None

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> object:
        del context_id, deadline
        self.submitted.append(command)
        if isinstance(command.data, RecordExternalEventFire):
            self.fired.append(command.data)
        return None


def _record() -> ContextRecord:
    return ContextRecord(
        context_id=_CONTEXT,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Watch fixture",
        instructions="Reconcile actual held file sources",
    )


def _watch_state(*, runs, events) -> ContextState:
    return ContextState(record=_record(), runs=runs, events=events)


def _run(run_id: RunId, phase: RunPhase) -> RunRecord:
    return RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=_CONTEXT,
            run_id=run_id,
            operation_id=OperationId(f"operation:{run_id}"),
        ),
        responsible_endpoint_id=context_endpoint_id(_CONTEXT),
        driver=LlmDriverSpec(model_id=None, description="Watch actual directory"),
        configuration=resolve_context(
            ContextLineage(nodes=(_record(),)),
            defaults=ExecutionSettings(sandbox=SandboxMode.WORKSPACE_WRITE),
        ),
        phase=phase,
        attempt=AttemptOrdinal(1),
        admitted_message_id=MessageId(f"admitted:{run_id}"),
        admitted_at=OccurredAt(1),
        transition_message_id=MessageId(f"transition:{run_id}"),
        transitioned_at=OccurredAt(2),
        started_at=OccurredAt(2),
        settled_at=OccurredAt(3) if phase is RunPhase.SUCCEEDED else None,
        system_recovery_ceiling=3,
    )


def _a_step_exits(runtime: _Runtime) -> None:
    """Agent code ran: every live Run records a Step exit as its next transition."""

    state = runtime.state
    runtime.state = state.model_copy(
        update={
            "runs": tuple(
                run
                if run.phase in SETTLED_RUN_PHASES
                else run.model_copy(
                    update={
                        "transition_message_id": MessageId(
                            f"{run.transition_message_id}:exit"
                        )
                    }
                )
                for run in state.runs
            )
        }
    )


async def _after_a_step(bindings: EventSourceBindingRuntime, runtime: _Runtime) -> None:
    """The advance a Step exit commits, the moment the Agent's writes are read."""

    _a_step_exits(runtime)
    await bindings.reconcile(_CONTEXT)


def _watch_bindings(*, runtime, settle_seconds=0.0, clock=time.monotonic):
    # Most tests here are about which changes are seen. With no settle window a
    # file that reads the same twice in the pass that saw it fires in that pass.
    return EventSourceBindingRuntime(
        runtime=runtime,
        file_sources=file_watch_authority(runtime, runtime.root),
        settle_seconds=settle_seconds,
        clock=clock,
    )


def _subscription(
    run_id: RunId,
    *,
    root: Path,
    changes: tuple[FileChangeKind, ...] = (FileChangeKind.MODIFIED,),
    origin: EventSubscriptionOrigin = EventSubscriptionOrigin.AGENT,
) -> EventSubscription:
    directory = root / str(run_id) / "workdir"
    directory.mkdir(parents=True, exist_ok=True)
    return EventSubscription(
        filesystem_source=prepared_host_watch_source(directory),
        subscription_id=SubscriptionId(f"event:instructions:run_workdir:{run_id}"),
        owner_context_id=_CONTEXT,
        registered_by_run_id=run_id,
        origin=origin,
        source=FileEventSource(paths=("AGENTS.md",), changes=changes, recursive=False),
    )


def _context_state(
    root: Path,
    run_count: int,
    *,
    retain_active_history: bool = False,
) -> ContextState:
    """A Context with retained subscriptions; only its latest Run is live."""

    runs: list[RunRecord] = []
    events = EventState()
    for index in range(run_count):
        run_id = RunId(f"run-{index}")
        (root / str(run_id) / "workdir").mkdir(parents=True)
        live = index == run_count - 1
        runs.append(_run(run_id, RunPhase.RUNNING if live else RunPhase.SUCCEEDED))
        events = events.register(
            _subscription(
                run_id,
                root=root,
            ),
            MessageId(f"sub-{index}"),
        )
    if not retain_active_history:
        events = events.cancel(
            frozenset(
                record.subscription.subscription_id
                for record in events.subscriptions
                if record.subscription.registered_by_run_id
                != RunId(f"run-{run_count - 1}")
            )
        )
    return _watch_state(runs=tuple(runs), events=events)


class _QuietNotifications(NativeNotifications):
    async def receive(self) -> tuple[NativeNotificationHint, ...]:
        await anyio.sleep_forever()
        raise AssertionError("Quiet notification receiver resumed")


class _Watchers:
    """Retain real native resources, suppressing only delivery hints."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, ...]] = []
        self.roots: tuple[NativeNotificationRoot, ...] = ()
        self.ready = anyio.Event()
        self.send_hints, self.receive_hints = anyio.create_memory_object_stream(100)
        self.processed: anyio.Event | None = None
        # Every directory a census armed, by source token and relative path,
        # in the order it armed them: each one it listed.
        self.armed: list[tuple[str, str]] = []
        self._moved = anyio.Event()

    async def started(self, count: int) -> None:
        """Wait until `count` watchers finished their real installation.

        The native resource starts on a worker thread, which no wait for
        blocked tasks observes.
        """

        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while len(self.asked) < count:
                await self._moved.wait()

    async def deliver(self, batch: set[tuple[str, str, Change]]) -> None:
        await self.deliver_hints(
            tuple(
                NativeNotificationHint(
                    source_token=token, relative=relative, change=change
                )
                for token, relative, change in batch
            )
        )

    async def deliver_hints(self, hints: tuple[NativeNotificationHint, ...]) -> None:
        await self.ready.wait()
        processed = anyio.Event()
        await self.send_hints.send((hints, processed))
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await processed.wait()

    def batch(self, changes: set[tuple[Change, str]]) -> set[tuple[str, str, Change]]:
        """Translate untrusted hints using roots actually accepted at OS readiness."""
        return {
            (root.token, str(Path(path).relative_to(root.host_path)), change)
            for change, path in changes
            for root in self.roots
            if root.host_path is not None and Path(path).is_relative_to(root.host_path)
        }

    def __call__(
        self, roots: tuple[NativeNotificationRoot, ...]
    ) -> NativeNotifications:
        asked = self.asked
        owner = self

        class Observed(_QuietNotifications):
            async def start(self) -> None:
                await super().start()
                owner.roots = roots
                asked.append(
                    tuple(
                        sorted(
                            str(root.host_path)
                            for root in roots
                            if root.host_path is not None
                        )
                    )
                )
                moved, owner._moved = owner._moved, anyio.Event()
                moved.set()

            def watch_directory(
                self, token: str, relative: str, descriptor: int
            ) -> None:
                super().watch_directory(token, relative, descriptor)
                owner.armed.append((token, relative))

            async def receive(self) -> tuple[NativeNotificationHint, ...]:
                # The binding reaches receive only after both installation
                # censuses have settled. Inject subsequent hints after that
                # real installation window, not alongside its first delta.
                owner.ready.set()
                if owner.processed is not None:
                    owner.processed.set()
                hints, owner.processed = await owner.receive_hints.receive()
                return hints

        return Observed(roots)


async def _measure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_count: int,
) -> tuple[int, int, Sequence[Command]]:
    """Filesystem calls of three unchanged advances and one notification."""

    root = (tmp_path / f"context-{run_count}").resolve()
    state = _context_state(root, run_count)
    live_run = RunId(f"run-{run_count - 1}")
    changed = root / str(live_run) / "workdir" / "AGENTS.md"
    changed.write_text("one\n")
    runtime = _Runtime(root, state)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()
        await anyio.wait_all_tasks_blocked()
        assert len(watchers.asked) == 1
        assert len(watchers.asked[0]) == 1

        counted = count_path_calls(monkeypatch, "resolve", "is_dir", "exists", "stat")
        for _ in range(3):
            await bindings.reconcile(_CONTEXT)
        advance_calls = counted.total()
        await anyio.wait_all_tasks_blocked()
        assert len(watchers.asked) == 1

        counted.reset()
        changed.write_text("two, longer\n")
        await watchers.deliver(watchers.batch({(Change.modified, str(changed))}))
        notification_calls = counted.total()
        monkeypatch.undo()
        await bindings.close()
    return advance_calls, notification_calls, tuple(runtime.submitted)


@pytest.mark.anyio
async def test_an_unchanged_advance_and_one_notification_cost_the_same_at_any_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small_advance, small_notification, small_fired = await _measure(
        tmp_path, monkeypatch, 4
    )
    large_advance, large_notification, large_fired = await _measure(
        tmp_path, monkeypatch, 64
    )

    assert (large_advance, large_notification) == (small_advance, small_notification)
    for fired, run_count in ((small_fired, 4), (large_fired, 64)):
        assert len(fired) == 1
        command = fired[0]
        assert command.name == RECORD_EXTERNAL_EVENT_FIRE
        assert isinstance(command.data, RecordExternalEventFire)
        assert command.data.subscription_id == SubscriptionId(
            f"event:instructions:run_workdir:run-{run_count - 1}"
        )


@pytest.mark.anyio
async def test_a_retained_default_instruction_watch_stays_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    state, run_id, workdir = _agent_context(root)
    historical = _subscription(
        run_id,
        root=root,
        origin=EventSubscriptionOrigin.RUNTIME,
    )
    state = state.model_copy(
        update={"events": state.events.register(historical, MessageId("old-default"))}
    )
    retained = state.events.require(historical.subscription_id)
    instructions = workdir / "AGENTS.md"
    instructions.write_text("Original instructions.\n")
    runtime = _Runtime(root, state)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        await anyio.wait_all_tasks_blocked()
        instructions.write_text("Revised instructions.\n")
        await _after_a_step(bindings, runtime)
        assert watchers.asked == []
        assert runtime.submitted == []

        # The same path still works for a separately authorized Agent Event.
        explicit = _subscription(run_id, root=root).model_copy(
            update={
                "subscription_id": SubscriptionId("event:instructions:explicit-agent")
            }
        )
        runtime.registered.append((MessageId("explicit"), time.time() + 1.0))
        runtime.state = runtime.state.model_copy(
            update={
                "events": runtime.state.events.register(explicit, MessageId("explicit"))
            }
        )
        await bindings.reconcile(_CONTEXT)
        await watchers.started(1)
        await anyio.wait_all_tasks_blocked()
        instructions.write_text("Explicitly observed instruction change.\n")
        await _after_a_step(bindings, runtime)
        assert _fires(runtime.submitted) == [
            (str(explicit.subscription_id), "AGENTS.md", FileChangeKind.MODIFIED)
        ]
        assert runtime.state.events.require(historical.subscription_id) == retained
        await bindings.close()


@pytest.mark.anyio
async def test_context_agent_watches_survive_their_registering_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    runtime = _Runtime(root, _context_state(root, 4, retain_active_history=True))
    changed = root / "run-0" / "workdir" / "AGENTS.md"
    changed.write_text("one\n")
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        await watchers.started(1)
        await anyio.wait_all_tasks_blocked()
        assert watchers.asked == [
            tuple(str(root / f"run-{index}" / "workdir") for index in range(4))
        ]
        changed.write_text("two, longer\n")
        await watchers.deliver(watchers.batch({(Change.modified, str(changed))}))
        assert _fires(runtime.submitted) == [
            (
                "event:instructions:run_workdir:run-0",
                "AGENTS.md",
                FileChangeKind.MODIFIED,
            ),
        ]
        await bindings.close()


@pytest.mark.anyio
async def test_a_workspace_created_after_its_subscription_is_watched_at_the_next_advance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing in Context state changes when a Run workspace appears on disk."""

    root = tmp_path.resolve()
    run_id = RunId("run-late")
    state = _watch_state(
        runs=(_run(run_id, RunPhase.RUNNING),),
        events=EventState().register(
            _subscription(run_id, root=root), MessageId("sub-late")
        ),
    )
    workspace = root / str(run_id) / "workdir"
    withdrawn = root / "withdrawn-workdir"
    workspace.rename(withdrawn)
    runtime = _Runtime(root, state)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        assert watchers.asked == []

        withdrawn.rename(workspace)
        await bindings.reconcile(_CONTEXT)
        await watchers.started(1)
        await anyio.wait_all_tasks_blocked()
        assert watchers.asked == [(str(workspace),)]
        await bindings.close()


@pytest.mark.anyio
async def test_a_new_subscription_replaces_the_watcher_with_every_asked_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    first, second = RunId("run-a"), RunId("run-b")
    for run_id in (first, second):
        (root / str(run_id) / "workdir").mkdir(parents=True)
    runs = (_run(first, RunPhase.SUCCEEDED), _run(second, RunPhase.RUNNING))
    one = EventState().register(_subscription(first, root=root), MessageId("sub-a"))
    runtime = _Runtime(root, _watch_state(runs=runs, events=one))
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        await watchers.started(1)
        await anyio.wait_all_tasks_blocked()
        runtime.state = _watch_state(
            runs=runs,
            events=one.register(_subscription(second, root=root), MessageId("sub-b")),
        )
        await bindings.reconcile(_CONTEXT)
        await watchers.started(2)
        await anyio.wait_all_tasks_blocked()
        assert watchers.asked == [
            (str(root / "run-a" / "workdir"),),
            (str(root / "run-a" / "workdir"), str(root / "run-b" / "workdir")),
        ]
        await bindings.close()


def _agent_context(
    root: Path, *, extra: EventSubscription | None = None
) -> tuple[ContextState, RunId, Path]:
    """One live Run with its workspace and optional explicit subscription."""

    run_id = RunId("run-live")
    workdir = root / str(run_id) / "workdir"
    workdir.mkdir(parents=True, exist_ok=True)
    events = EventState()
    if extra is not None:
        events = events.register(extra, MessageId("sub-extra"))
    state = _watch_state(runs=(_run(run_id, RunPhase.RUNNING),), events=events)
    return state, run_id, workdir


def _fires(submitted: Sequence[Command]) -> list[tuple[str, str, FileChangeKind]]:
    fired: list[tuple[str, str, FileChangeKind]] = []
    for command in submitted:
        assert command.name == RECORD_EXTERNAL_EVENT_FIRE
        assert isinstance(command.data, RecordExternalEventFire)
        source = command.data.source
        assert isinstance(source, FileEventValue)
        fired.append((str(command.data.subscription_id), source.path, source.change))
    return fired


def _agent_subscription(
    root: Path,
    *paths: str,
    changes: tuple[FileChangeKind, ...] = (FileChangeKind.CREATED,),
) -> EventSubscription:
    directory = root / "run-live" / "workdir"
    directory.mkdir(parents=True, exist_ok=True)
    return EventSubscription(
        filesystem_source=prepared_host_watch_source(directory),
        origin=EventSubscriptionOrigin.AGENT,
        subscription_id=SubscriptionId("event:agent-notes"),
        owner_context_id=_CONTEXT,
        registered_by_run_id=RunId("run-live"),
        source=FileEventSource(paths=paths, changes=changes),
    )


@pytest.mark.anyio
async def test_an_agent_entry_changed_without_a_notification_fires_at_the_next_step_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    subscription = _agent_subscription(
        root, "notes.txt", "inbox/*.txt", changes=tuple(FileChangeKind)
    )
    state, _, workdir = _agent_context(root, extra=subscription)
    (workdir / "inbox").mkdir()
    (workdir / "inbox" / "old.txt").write_text("already here\n")
    runtime = _Runtime(root, state)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        # What is there when the binding first looks is the baseline.
        await bindings.reconcile(_CONTEXT)
        assert runtime.submitted == []

        (workdir / "notes.txt").write_text("a note\n")
        (workdir / "inbox" / "hit.txt").write_text("a match\n")
        (workdir / "inbox" / "ignored.md").write_text("not a match\n")
        (workdir / "inbox" / "old.txt").write_text("already here, and longer\n")
        for _ in range(3):
            await _after_a_step(bindings, runtime)
        assert sorted(_fires(runtime.submitted)) == [
            ("event:agent-notes", "inbox/hit.txt", FileChangeKind.CREATED),
            ("event:agent-notes", "inbox/old.txt", FileChangeKind.MODIFIED),
            ("event:agent-notes", "notes.txt", FileChangeKind.CREATED),
        ]

        runtime.submitted.clear()
        (workdir / "notes.txt").unlink()
        for _ in range(2):
            await _after_a_step(bindings, runtime)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "notes.txt", FileChangeKind.DELETED)
        ]
        await bindings.close()


@pytest.mark.anyio
async def test_a_change_the_subscription_did_not_ask_for_does_not_fire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    state, _, workdir = _agent_context(
        root, extra=_agent_subscription(root, "notes.txt")
    )
    runtime = _Runtime(root, state)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        (workdir / "notes.txt").write_text("a note\n")
        await _after_a_step(bindings, runtime)
        (workdir / "notes.txt").write_text("a longer note\n")
        await _after_a_step(bindings, runtime)
        (workdir / "notes.txt").unlink()
        await _after_a_step(bindings, runtime)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "notes.txt", FileChangeKind.CREATED)
        ]
        await bindings.close()


@pytest.mark.anyio
async def test_a_notification_and_the_comparison_fire_an_agent_change_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    state, _, workdir = _agent_context(
        root, extra=_agent_subscription(root, "inbox/*.txt")
    )
    (workdir / "inbox").mkdir()
    runtime = _Runtime(root, state)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)

        # The notification arrives first, then Step exits follow.
        first = workdir / "inbox" / "first.txt"
        first.write_text("one\n")
        await watchers.deliver(watchers.batch({(Change.added, str(first))}))
        for _ in range(3):
            await _after_a_step(bindings, runtime)

        # A Step exit sees the change first, then its notification arrives.
        second = workdir / "inbox" / "second.txt"
        second.write_text("two\n")
        await _after_a_step(bindings, runtime)
        await watchers.deliver(watchers.batch({(Change.added, str(second))}))

        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/first.txt", FileChangeKind.CREATED),
            ("event:agent-notes", "inbox/second.txt", FileChangeKind.CREATED),
        ]
        await bindings.close()


@pytest.mark.anyio
async def test_a_path_no_listing_holds_fires_from_a_notification_or_the_kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    subscription = _agent_subscription(root, "logs/**/*.log", "inbox/*.txt")
    state, _, workdir = _agent_context(root, extra=subscription)
    runtime = _Runtime(root, state)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()

        deep = workdir / "logs" / "deep" / "run.log"
        deep.parent.mkdir(parents=True)
        deep.write_text("a line\n")
        # `inbox/*.txt` also matches below the directory it names, where the
        # listing of `inbox` does not reach.
        nested = workdir / "inbox" / "week" / "late.txt"
        nested.parent.mkdir(parents=True)
        nested.write_text("late\n")
        for _ in range(3):
            await _after_a_step(bindings, runtime)
        # Where the platform offers kqueue, the kernel reports the directories
        # these patterns name and the census they run finds both files; with
        # none, only a notification fires them.
        if _KERNEL_NOTIFICATIONS:
            assert len(_fires(runtime.submitted)) == 2
        else:
            assert runtime.submitted == []

        batch = watchers.batch({(Change.added, str(deep)), (Change.added, str(nested))})
        assert {relative for _, relative, _ in batch} == {
            "logs/deep/run.log",
            "inbox/week/late.txt",
        }
        await watchers.deliver(batch)
        await bindings.reconcile(_CONTEXT)
        assert sorted(_fires(runtime.submitted)) == [
            ("event:agent-notes", "inbox/week/late.txt", FileChangeKind.CREATED),
            ("event:agent-notes", "logs/deep/run.log", FileChangeKind.CREATED),
        ]
        await bindings.close()


@pytest.mark.anyio
async def test_an_entry_written_before_its_subscription_is_first_read_still_fires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    state, _, workdir = _agent_context(root)
    (workdir / "inbox").mkdir()
    before = workdir / "inbox" / "before.txt"
    before.write_text("written before the subscription\n")
    registered_at = time.time()
    os.utime(before, (registered_at - 60.0, registered_at - 60.0))
    runtime = _Runtime(root, state)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)

        # The subscription commits and the Step writes before the binding has
        # read the directory once on the subscription's behalf.
        runtime.registered.append((MessageId("sub-agent"), registered_at))
        runtime.state = _watch_state(
            runs=state.runs,
            events=state.events.register(
                _agent_subscription(root, "inbox/*.txt"), MessageId("sub-agent")
            ),
        )
        after = workdir / "inbox" / "after.txt"
        after.write_text("written after the subscription\n")
        os.utime(after, (registered_at + 1.0, registered_at + 1.0))
        for _ in range(3):
            await bindings.reconcile(_CONTEXT)

        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/after.txt", FileChangeKind.CREATED)
        ]
        await bindings.close()


@pytest.mark.anyio
async def test_a_subscription_logged_before_its_state_is_seen_still_gets_its_first_judgement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Several registrations commit in one Step, while the binding looks between them.

    The binding's reading of the registration Messages for the first
    subscription already finds the later ones in the log. The later
    subscription's entry, written after its registration, must still fire.
    """

    root = tmp_path.resolve()
    state, _, workdir = _agent_context(root)
    (workdir / "second").mkdir()
    runtime = _Runtime(root, state)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    first = _agent_subscription(root, "first/*.txt")
    second = _agent_subscription(root, "second/*.txt").model_copy(
        update={"subscription_id": SubscriptionId("event:agent-second")}
    )
    (workdir / "first").mkdir()
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)

        registered_at = time.time()
        runtime.registered.extend(
            [
                (MessageId("sub-first"), registered_at),
                (MessageId("sub-second"), registered_at),
            ]
        )
        runtime.logged[MessageId("sub-first")] = first
        runtime.logged[MessageId("sub-second")] = second
        runtime.state = _watch_state(
            runs=state.runs,
            events=state.events.register(first, MessageId("sub-first")),
        )
        await bindings.reconcile(_CONTEXT)

        runtime.state = _watch_state(
            runs=state.runs,
            events=state.events.register(first, MessageId("sub-first")).register(
                second, MessageId("sub-second")
            ),
        )
        written = workdir / "second" / "after.txt"
        written.write_text("written after the registration\n")
        os.utime(written, (registered_at + 1.0, registered_at + 1.0))
        for _ in range(3):
            await _after_a_step(bindings, runtime)

        assert _fires(runtime.submitted) == [
            ("event:agent-second", "second/after.txt", FileChangeKind.CREATED)
        ]
        await bindings.close()


def _restarted_binding(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    subscription: EventSubscription,
    *,
    registered_at: float,
    before: Mapping[str, float],
    fire_count: int = 0,
) -> tuple[_Runtime, EventSourceBindingRuntime, Path]:
    """A new Host's binding over a subscription a previous Host registered.

    `before` names what was written, and when, before the new Host opened.
    """

    state, _, workdir = _agent_context(root, extra=subscription)
    for relative, moment in before.items():
        _write_at(workdir / relative, moment)
    events = state.events.model_copy(
        update={
            "subscriptions": tuple(
                record.model_copy(update={"fire_count": fire_count})
                if record.subscription.subscription_id == subscription.subscription_id
                else record
                for record in state.events.subscriptions
            )
        }
    )
    runtime = _Runtime(root, _watch_state(runs=state.runs, events=events))
    runtime.registered = [(MessageId("sub-extra"), registered_at)]
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    return (
        runtime,
        _watch_bindings(runtime=runtime),
        workdir,
    )


def _write_at(path: Path, moment: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("an entry\n")
    os.utime(path, (moment, moment))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ((FileChangeKind.CREATED,), FileChangeKind.CREATED),
        ((FileChangeKind.MODIFIED,), FileChangeKind.MODIFIED),
        ((FileChangeKind.CREATED, FileChangeKind.MODIFIED), FileChangeKind.CREATED),
    ],
)
async def test_an_unfired_subscription_fires_once_for_an_entry_written_since_registration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changes: tuple[FileChangeKind, ...],
    expected: FileChangeKind,
) -> None:
    registered_at = time.time() - 100.0
    runtime, bindings, _ = _restarted_binding(
        tmp_path.resolve(),
        monkeypatch,
        _agent_subscription(tmp_path.resolve(), "inbox/*.txt", changes=changes),
        registered_at=registered_at,
        before={
            "inbox/older.txt": registered_at - 60.0,
            "inbox/since.txt": registered_at + 60.0,
        },
    )
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        for _ in range(3):
            await bindings.reconcile(_CONTEXT)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/since.txt", expected)
        ]
        await bindings.close()


@pytest.mark.anyio
async def test_a_subscription_that_already_fired_takes_the_baseline_when_first_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered_at = time.time() - 100.0
    runtime, bindings, workdir = _restarted_binding(
        tmp_path.resolve(),
        monkeypatch,
        _agent_subscription(tmp_path.resolve(), "inbox/*.txt"),
        registered_at=registered_at,
        before={"inbox/fired.txt": registered_at + 60.0},
        fire_count=1,
    )
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        for _ in range(3):
            await bindings.reconcile(_CONTEXT)
        assert runtime.submitted == []

        (workdir / "inbox" / "later.txt").write_text("after the baseline\n")
        await _after_a_step(bindings, runtime)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/later.txt", FileChangeKind.CREATED)
        ]
        await bindings.close()


async def _fires_of_a_binding(
    runtime: _Runtime, bindings: EventSourceBindingRuntime, watchers: _Watchers
) -> list[tuple[str, str, FileChangeKind]]:
    """What one binding's first look fires, with no notification delivered."""

    runtime.submitted.clear()
    watchers.ready = anyio.Event()
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()
        await _after_a_step(bindings, runtime)
        await bindings.stop(_CONTEXT)
    return sorted(_fires(runtime.submitted))


@pytest.mark.anyio
@pytest.mark.parametrize("pattern", ["inbox/*.txt", "inbox/**/*.txt"])
async def test_what_changes_while_no_binding_watches_fires_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pattern: str
) -> None:
    """A listed and a recursive pattern, before a first and a second binding."""

    registered_at = time.time() - 100.0
    watchers = _Watchers()
    old = {"inbox/a/old.txt": registered_at - 60.0, "aside/a/x": registered_at - 60.0}
    runtime, bindings, workdir = _restarted_binding(
        tmp_path.resolve(),
        monkeypatch,
        _agent_subscription(tmp_path.resolve(), pattern),
        registered_at=registered_at,
        before={**old, "inbox/old.txt": registered_at + 60.0},
        fire_count=1,
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    folder = "inbox" if pattern == "inbox/*.txt" else "inbox/a"
    for moment in ("opening", "replacing"):
        (workdir / folder / f"{moment}.txt").write_text("written\n")
        # A move keeps the modification time, which says nothing here.
        aside = workdir / "aside" / f"{moment}-moved.txt"
        _write_at(aside, registered_at - 60.0)
        aside.rename(workdir / folder / aside.name)
        assert await _fires_of_a_binding(runtime, bindings, watchers) == [
            (
                "event:agent-notes",
                f"{folder}/{moment}-moved.txt",
                FileChangeKind.CREATED,
            ),
            ("event:agent-notes", f"{folder}/{moment}.txt", FileChangeKind.CREATED),
        ]
    assert await _fires_of_a_binding(runtime, bindings, watchers) == []

    # An archived Context watches nothing: what is written then is its baseline.
    (workdir / folder / "archived.txt").write_text("written\n")
    runtime.reopened_at = time.time() + 1.0
    assert await _fires_of_a_binding(runtime, bindings, watchers) == []
    await bindings.close()


@pytest.mark.anyio
@pytest.mark.parametrize("pattern", ["inbox/*.txt", "inbox/**/*.txt"])
async def test_what_a_killed_binding_had_not_told_is_told_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pattern: str
) -> None:
    """A kill keeps what was stored before it, so the test puts that back."""

    registered_at = time.time() - 100.0
    watchers = _Watchers()
    runtime, bindings, workdir = _restarted_binding(
        tmp_path.resolve(),
        monkeypatch,
        _agent_subscription(
            tmp_path.resolve(),
            pattern,
            changes=(FileChangeKind.CREATED, FileChangeKind.MODIFIED),
        ),
        registered_at=registered_at,
        before={"inbox/a/old.txt": registered_at - 60.0},
        fire_count=1,
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    folder = "inbox" if pattern == "inbox/*.txt" else "inbox/a"
    for name in ("told", "rewritten"):
        (workdir / folder / f"{name}.txt").write_text("written\n")
    assert len(await _fires_of_a_binding(runtime, bindings, watchers)) == 2
    (stored,) = tmp_path.resolve().rglob("files-read")
    before_the_kill = stored.read_text()

    (workdir / folder / "unread.txt").write_text("written while the Host ran\n")
    (workdir / folder / "rewritten.txt").write_text("written again\n")
    # Its content was told; only its attributes changed since.
    (workdir / folder / "told.txt").chmod(0o600)
    stored.write_text(before_the_kill)
    restarted = _watch_bindings(runtime=runtime)
    assert await _fires_of_a_binding(runtime, restarted, watchers) == [
        ("event:agent-notes", f"{folder}/rewritten.txt", FileChangeKind.MODIFIED),
        ("event:agent-notes", f"{folder}/unread.txt", FileChangeKind.CREATED),
    ]
    # Killed again before it could store that it told them.
    stored.write_text(before_the_kill)
    again = _watch_bindings(runtime=runtime)
    assert await _fires_of_a_binding(runtime, again, watchers) == []
    await bindings.close()


@pytest.mark.anyio
async def test_a_file_still_settling_when_the_host_dies_is_told_by_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered_at = time.time() - 100.0
    watchers = _Watchers()
    runtime, _, workdir = _restarted_binding(
        tmp_path.resolve(),
        monkeypatch,
        _agent_subscription(tmp_path.resolve(), "inbox/*.txt"),
        registered_at=registered_at,
        before={"inbox/old.txt": registered_at - 60.0},
        fire_count=1,
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    slow = _watch_bindings(runtime=runtime, settle_seconds=3600.0)
    async with anyio.create_task_group() as task_group:
        await slow.start(_CONTEXT, task_group)
        await slow.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()
        (workdir / "inbox" / "slow.txt").write_text("written\n")
        await _after_a_step(slow, runtime)
        assert runtime.submitted == []
        await slow.stop(_CONTEXT)
    assert await _fires_of_a_binding(
        runtime, _watch_bindings(runtime=runtime), watchers
    ) == [("event:agent-notes", "inbox/slow.txt", FileChangeKind.CREATED)]


@pytest.mark.anyio
async def test_a_change_after_the_first_reading_of_an_unfired_subscription_fires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered_at = time.time() - 100.0
    runtime, bindings, workdir = _restarted_binding(
        tmp_path.resolve(),
        monkeypatch,
        _agent_subscription(
            tmp_path.resolve(), "inbox/*.txt", changes=tuple(FileChangeKind)
        ),
        registered_at=registered_at,
        before={"inbox/entry.txt": registered_at - 60.0},
    )
    entry = workdir / "inbox" / "entry.txt"
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        assert runtime.submitted == []

        entry.write_text("modified and longer\n")
        await _after_a_step(bindings, runtime)
        entry.unlink()
        await _after_a_step(bindings, runtime)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/entry.txt", FileChangeKind.MODIFIED),
            ("event:agent-notes", "inbox/entry.txt", FileChangeKind.DELETED),
        ]
        await bindings.close()


class _ArmBarrier:
    """Delay actual OS installation without fabricating its ready result."""

    def __init__(self, *, quiet: bool) -> None:
        self.reached = anyio.Event()
        self.released = anyio.Event()
        self.quiet = quiet

    def __call__(
        self, roots: tuple[NativeNotificationRoot, ...]
    ) -> NativeNotifications:
        barrier = self

        class Delayed(NativeNotifications):
            async def start(self) -> None:
                try:
                    barrier.reached.set()
                    await barrier.released.wait()
                    await super().start()
                except BaseException:
                    await self.aclose()
                    raise

            async def receive(self) -> tuple[NativeNotificationHint, ...]:
                if barrier.quiet:
                    await anyio.sleep_forever()
                    raise AssertionError("Quiet receiver resumed")
                return await super().receive()

        return Delayed(roots)


async def _installation_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, quiet: bool
) -> None:
    root = tmp_path.resolve()
    subscription = _agent_subscription(root, "inbox/*.txt")
    state, _, workdir = _agent_context(root, extra=subscription)
    (workdir / "inbox").mkdir()
    runtime = _Runtime(root, state)
    barrier = _ArmBarrier(quiet=quiet)
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", barrier
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        await barrier.reached.wait()
        assert runtime.submitted == []
        (workdir / "inbox" / "hit.txt").write_text("a match\n")
        barrier.released.set()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not runtime.submitted:
                await anyio.sleep(0.01)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/hit.txt", FileChangeKind.CREATED)
        ]
        await bindings.close()


@pytest.mark.anyio
async def test_a_write_before_native_installation_fires_even_if_hints_are_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _installation_window(tmp_path, monkeypatch, quiet=True)


@pytest.mark.anyio
async def test_real_native_installation_closes_the_prearming_write_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _installation_window(tmp_path, monkeypatch, quiet=False)


@pytest.mark.anyio
async def test_a_failed_notifier_costs_the_context_its_watcher_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    subscription = _agent_subscription(root, "inbox/*.txt")
    state, _, workdir = _agent_context(root, extra=subscription)
    (workdir / "inbox").mkdir()
    runtime = _Runtime(root, state)

    attempted = anyio.Event()

    class FailedNotifications(NativeNotifications):
        async def start(self) -> None:
            await super().start()
            await self.aclose()
            attempted.set()
            raise OSError("Native notification installation failed")

    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications",
        FailedNotifications,
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await attempted.wait()
        await anyio.wait_all_tasks_blocked()
        (workdir / "inbox" / "hit.txt").write_text("a match\n")
        await _after_a_step(bindings, runtime)
        stated = [
            command
            for command in runtime.submitted
            if command.name == RECORD_SOURCE_FAILURE
        ]
        assert [
            RecordSourceFailure.model_validate(command.data).handling
            for command in stated
        ] == [SourceHandling.UNAVAILABLE]
        assert _fires(
            [command for command in runtime.submitted if command not in stated]
        ) == [("event:agent-notes", "inbox/hit.txt", FileChangeKind.CREATED)]
        await bindings.close()


@pytest.mark.anyio
async def test_an_idle_native_watcher_performs_no_timed_filesystem_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    subscription = _agent_subscription(root, "inbox/*.txt")
    state, _, workdir = _agent_context(root, extra=subscription)
    (workdir / "inbox").mkdir()
    runtime = _Runtime(root, state)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()
        await anyio.wait_all_tasks_blocked()
        counted = count_path_calls(monkeypatch, "resolve", "is_dir", "exists", "stat")
        for _ in range(3):
            await anyio.wait_all_tasks_blocked()
        assert counted.total() == 0
        assert runtime.submitted == []
        (workdir / "inbox" / "hit.txt").write_text("a match\n")
        await _after_a_step(bindings, runtime)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/hit.txt", FileChangeKind.CREATED)
        ]
        await bindings.close()


@pytest.mark.anyio
async def test_a_directory_over_the_limit_follows_a_notification_or_the_kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    subscription = _agent_subscription(root, "inbox/*.txt", "notes.txt")
    state, _, workdir = _agent_context(root, extra=subscription)
    (workdir / "inbox").mkdir()
    for index in range(4):
        (workdir / "inbox" / f"old-{index}.txt").write_text("old\n")
    runtime = _Runtime(root, state)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.COMPARED_DIRECTORY_ENTRY_LIMIT", 3
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()
        hit = workdir / "inbox" / "hit.txt"
        hit.write_text("a match\n")
        for _ in range(3):
            await _after_a_step(bindings, runtime)
        # The comparison does not hold this directory; where the platform
        # offers kqueue the kernel's notification for it runs the census.
        assert len(runtime.submitted) == (1 if _KERNEL_NOTIFICATIONS else 0)

        batch = watchers.batch({(Change.added, str(hit))})
        assert {relative for _, relative, _ in batch} == {"inbox/hit.txt"}
        await watchers.deliver(batch)
        await bindings.reconcile(_CONTEXT)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/hit.txt", FileChangeKind.CREATED)
        ]
        await bindings.close()


class _WriteBetweenCensuses(_Watchers):
    """Write a file after a starting watcher's first census, before its second."""

    def __init__(self, write: Path) -> None:
        super().__init__()
        self.write = write

    def __call__(
        self, roots: tuple[NativeNotificationRoot, ...]
    ) -> NativeNotifications:
        owner = self

        class Writing(_QuietNotifications):
            censuses = 0

            async def start(self) -> None:
                await super().start()
                owner.roots = roots

            def retain_directories(self, paths: frozenset[tuple[str, str]]) -> None:
                super().retain_directories(paths)
                self.censuses += 1
                if self.censuses == 1:
                    owner.write.parent.mkdir(parents=True, exist_ok=True)
                    owner.write.write_text("a line\n")
                    # A busy Host reaches this census well after the
                    # subscription was registered.
                    later = time.time() + 60.0
                    os.utime(owner.write, (later, later))

            async def receive(self) -> tuple[NativeNotificationHint, ...]:
                owner.ready.set()
                if owner.processed is not None:
                    owner.processed.set()
                hints, owner.processed = await owner.receive_hints.receive()
                return hints

        return Writing(roots)


@pytest.mark.anyio
async def test_a_write_between_start_up_censuses_fires_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write while the first watcher starts fires once, whatever reports it.

    The write lands after the first census and before the second. The Host was
    open by then, so the recursive pattern's first reading owes it, although
    the subscription had fired before; the notification that arrives later
    for the same write adds nothing. The compared pattern fires from the
    comparison.
    """

    root = tmp_path.resolve()
    subscription = _agent_subscription(root, "logs/**/*.log", "logs/*.log")
    state, _, workdir = _agent_context(root, extra=subscription)
    events = state.events.model_copy(
        update={
            "subscriptions": tuple(
                record.model_copy(update={"fire_count": 1})
                if record.subscription.subscription_id == subscription.subscription_id
                else record
                for record in state.events.subscriptions
            )
        }
    )
    (workdir / "logs").mkdir()
    deep = workdir / "logs" / "deep" / "run.log"
    shallow = workdir / "logs" / "top.log"
    runtime = _Runtime(root, _watch_state(runs=state.runs, events=events))
    runtime.registered = [(MessageId("sub-extra"), time.time() - 100.0)]
    watchers = _WriteBetweenCensuses(deep)
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()
        assert await _fired_once(runtime) == [
            ("event:agent-notes", "logs/deep/run.log", FileChangeKind.CREATED)
        ]

        runtime.submitted.clear()
        shallow.write_text("a line\n")
        await _after_a_step(bindings, runtime)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "logs/top.log", FileChangeKind.CREATED)
        ]

        runtime.submitted.clear()
        await watchers.deliver(watchers.batch({(Change.added, str(deep))}))
        assert runtime.submitted == []
        await bindings.close()


async def _fired_once(runtime: _Runtime) -> list[tuple[str, str, FileChangeKind]]:
    """What has fired once a due file's submission, from any trigger, lands."""

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not runtime.submitted:
            await anyio.sleep(0.01)
    await anyio.wait_all_tasks_blocked()
    return _fires(runtime.submitted)


class _Clock:
    """The binding's clock, moved only by the test."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def _settling_binding(
    root: Path,
    pattern: str,
    task_group: anyio.abc.TaskGroup,
    monkeypatch: pytest.MonkeyPatch,
    *,
    settle_seconds: float,
    clock=time.monotonic,
):
    subscription = _agent_subscription(
        root, pattern, changes=(FileChangeKind.CREATED, FileChangeKind.MODIFIED)
    )
    state, _, workdir = _agent_context(root, extra=subscription)
    (workdir / "inbox").mkdir()
    runtime = _Runtime(root, state)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(
        runtime=runtime,
        settle_seconds=settle_seconds,
        clock=clock,
    )
    await bindings.start(_CONTEXT, task_group)
    await bindings.reconcile(_CONTEXT)
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await watchers.ready.wait()
    return bindings, runtime, watchers, workdir


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("pattern", "notified"),
    [("inbox/*.txt", False), ("**/*.txt", True)],
    ids=["compared", "notification-only"],
)
async def test_a_file_written_in_chunks_fires_once_after_its_last_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pattern: str, notified: bool
) -> None:
    clock = _Clock()
    async with anyio.create_task_group() as task_group:
        bindings, runtime, watchers, workdir = await _settling_binding(
            tmp_path.resolve(),
            pattern,
            task_group,
            monkeypatch,
            settle_seconds=2.0,
            clock=clock,
        )
        written = workdir / "inbox" / "report.txt"

        async def write(chunk: str, change: Change) -> None:
            with written.open("a") as stream:
                stream.write(chunk)
            if notified:
                await watchers.deliver(watchers.batch({(change, str(written))}))
            await _after_a_step(bindings, runtime)

        # Each chunk lands within the window of the one before it, and the
        # whole write takes longer than the window.
        await write("first chunk\n", Change.added)
        for _ in range(3):
            clock.now += 1.5
            await write("another chunk\n", Change.modified)
            assert runtime.submitted == []
        # Still within the window of the last write.
        clock.now += 1.5
        await _after_a_step(bindings, runtime)
        assert runtime.submitted == []

        clock.now += 1.0
        await _after_a_step(bindings, runtime)
        for _ in range(2):
            clock.now += 5.0
            await _after_a_step(bindings, runtime)
        assert await _fired_once(runtime) == [
            ("event:agent-notes", "inbox/report.txt", FileChangeKind.CREATED)
        ]
        await bindings.close()


@pytest.mark.anyio
async def test_a_file_that_keeps_growing_fires_only_once_it_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock()
    async with anyio.create_task_group() as task_group:
        bindings, runtime, _, workdir = await _settling_binding(
            tmp_path.resolve(),
            "inbox/*.txt",
            task_group,
            monkeypatch,
            settle_seconds=2.0,
            clock=clock,
        )
        log = workdir / "inbox" / "service.txt"
        log.write_text("started\n")
        await _after_a_step(bindings, runtime)
        for line in range(20):
            clock.now += 1.0
            with log.open("a") as stream:
                stream.write(f"line {line}\n")
            await _after_a_step(bindings, runtime)
        assert runtime.submitted == []

        clock.now += 2.0
        await _after_a_step(bindings, runtime)
        assert await _fired_once(runtime) == [
            ("event:agent-notes", "inbox/service.txt", FileChangeKind.CREATED)
        ]
        await bindings.close()


@pytest.mark.anyio
@pytest.mark.parametrize("arrival", ["written", "renamed"])
async def test_a_file_that_arrives_whole_fires_once_with_no_later_trigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arrival: str
) -> None:
    async with anyio.create_task_group() as task_group:
        bindings, runtime, _, workdir = await _settling_binding(
            tmp_path.resolve(),
            "inbox/*.txt",
            task_group,
            monkeypatch,
            settle_seconds=0.2,
        )
        arrived = workdir / "inbox" / "done.txt"
        if arrival == "written":
            arrived.write_text("all of it\n")
        else:
            partial = workdir / "done.part"
            partial.write_text("all of it\n")
            partial.rename(arrived)
        # The one moment that sees it; only the binding's own timer follows.
        await _after_a_step(bindings, runtime)
        await _fired_once(runtime)
        # Several windows later, still that one fire.
        await anyio.sleep(0.6)
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "inbox/done.txt", FileChangeKind.CREATED)
        ]
        await bindings.close()


def _tree(workdir: Path, directories: int, files: int) -> None:
    for index in range(directories):
        directory = workdir / "tree" / f"s{index}"
        directory.mkdir(parents=True)
        for name in range(files):
            (directory / f"f{name}.dat").write_text("x")


@pytest.mark.anyio
async def test_a_census_of_a_large_tree_lets_other_tasks_run_while_it_walks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    subscription = _agent_subscription(root, "**/*.txt")
    state, _, workdir = _agent_context(root, extra=subscription)
    _tree(workdir, 40, 25)
    flat = workdir / "flat"
    flat.mkdir()
    for name in range(1000):
        (flat / f"f{name}.dat").write_text("x")
    runtime = _Runtime(root, state)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    # How many turns another task took while the censuses had armed each
    # number of directories, and the most they armed between two such turns.
    turns: Counter[int] = Counter()
    most_between_turns = 0

    async def heartbeat() -> None:
        nonlocal most_between_turns
        last = 0
        while True:
            armed = len(watchers.armed)
            most_between_turns = max(most_between_turns, armed - last)
            last = armed
            turns[armed] += 1
            await checkpoint()

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(heartbeat)
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()

        # Every directory is listed apart: at most one between two turns.
        assert most_between_turns == 1
        # A directory of 1,000 entries is read over many turns, not in one.
        listed_flat = next(
            index
            for index, (_, relative) in enumerate(watchers.armed)
            if relative == "flat"
        )
        assert turns[listed_flat + 1] >= 1000 // 100

        # The census still reads the whole tree.
        added = workdir / "tree" / "s17" / "added.txt"
        added.write_text("found\n")
        await watchers.deliver(watchers.batch({(Change.added, str(added))}))
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "tree/s17/added.txt", FileChangeKind.CREATED)
        ]
        await bindings.close()
        task_group.cancel_scope.cancel()


@pytest.mark.anyio
async def test_a_hint_reads_again_only_the_directories_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    subscription = _agent_subscription(root, "**/*.txt")
    state, _, workdir = _agent_context(root, extra=subscription)
    _tree(workdir, 12, 4)
    runtime = _Runtime(root, state)
    watchers = _Watchers()
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications", watchers
    )
    bindings = _watch_bindings(runtime=runtime)
    every_directory = {"", "tree", *(f"tree/s{index}" for index in range(12))}

    def listed() -> set[str]:
        # The resident-content watch arms its root at every census.
        return {relative for _, relative in watchers.armed if relative}

    async with anyio.create_task_group() as task_group:
        await bindings.start(_CONTEXT, task_group)
        await bindings.reconcile(_CONTEXT)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await watchers.ready.wait()
        await anyio.wait_all_tasks_blocked()
        assert {relative for _, relative in watchers.armed} == every_directory

        # A file in one directory: that directory is listed again, alone.
        watchers.armed.clear()
        written = workdir / "tree" / "s7" / "note.txt"
        written.write_text("one\n")
        await watchers.deliver(watchers.batch({(Change.added, str(written))}))
        await anyio.wait_all_tasks_blocked()
        assert listed() == {"tree/s7"}

        # A directory arriving with a file in it: its tree is read too.
        watchers.armed.clear()
        arrived = workdir / "tree" / "s7" / "deep" / "late.txt"
        arrived.parent.mkdir()
        arrived.write_text("two\n")
        await watchers.deliver(
            watchers.batch(
                {(Change.added, str(arrived.parent)), (Change.added, str(arrived))}
            )
        )
        await anyio.wait_all_tasks_blocked()
        assert listed() == {"tree/s7", "tree/s7/deep"}
        assert _fires(runtime.submitted) == [
            ("event:agent-notes", "tree/s7/note.txt", FileChangeKind.CREATED),
            ("event:agent-notes", "tree/s7/deep/late.txt", FileChangeKind.CREATED),
        ]

        # A hint naming nothing reads the whole tree again.
        watchers.armed.clear()
        elsewhere = workdir / "tree" / "s2" / "other.txt"
        elsewhere.write_text("three\n")
        await watchers.deliver_hints((NativeNotificationHint(None),))
        await anyio.wait_all_tasks_blocked()
        assert listed() == (every_directory | {"tree/s7/deep"}) - {""}
        assert _fires(runtime.submitted)[-1] == (
            "event:agent-notes",
            "tree/s2/other.txt",
            FileChangeKind.CREATED,
        )
        await bindings.close()
