"""Context Event watchers outlive their registering Run and end with the Host."""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

import anyio
import httpx
import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.host_context_observation import wait_for_context_state, wait_for_run_phase
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sandbox_killing_inference import write_runtime_overlay
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.events import (
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    RegisterEventSubscription,
)
from perdura.api.http.deps import HostServerState
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.runtime import event_source_binding
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.native_notification import (
    NativeNotificationHint,
    NativeNotificationRoot,
)
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, RunId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    PublicContextControlRequest,
    PublicWorkspaceArchiveRequest,
)
from perdura.sdk import (
    ContextId as SDKContextId,
)
from returns.result import Success

_REAL_NOTIFICATIONS = event_source_binding.NativeNotifications


class _HeldWatches:
    """Observe armed native resource lifetimes without replacing the notifier."""

    def __init__(self) -> None:
        self._held: list[tuple[Path, ...]] = []
        self._changed = threading.Condition()

    def roots(self) -> frozenset[Path]:
        with self._changed:
            return frozenset(root for watcher in self._held for root in watcher)

    def notifications(
        self, roots: tuple[NativeNotificationRoot, ...]
    ) -> _ObservedNotifications:
        return _ObservedNotifications(self, roots)

    def acquired(self, roots: tuple[Path, ...]) -> None:
        with self._changed:
            self._held.append(roots)
            self._changed.notify_all()

    def released(self, roots: tuple[Path, ...]) -> None:
        with self._changed:
            self._held.remove(roots)
            self._changed.notify_all()

    async def wait_until(
        self, holds: Callable[[frozenset[Path]], bool], *, what: str
    ) -> None:
        def wait() -> bool:
            with self._changed:
                return self._changed.wait_for(
                    lambda: holds(
                        frozenset(root for watcher in self._held for root in watcher)
                    ),
                    RUNTIME_OBSERVATION_BUDGET_SECONDS,
                )

        if await anyio.to_thread.run_sync(wait):
            return
        raise AssertionError(
            "location=_HeldWatches.wait_until "
            f"cause=watcher roots did not reach {what!r} within "
            f"{RUNTIME_OBSERVATION_BUDGET_SECONDS}s "
            f"context=held={sorted(str(root) for root in self.roots())}"
        )


class _ObservedNotifications:
    """Delegate delivery and close before reporting a resource as released."""

    def __init__(
        self, watches: _HeldWatches, roots: tuple[NativeNotificationRoot, ...]
    ) -> None:
        self._watches = watches
        self._roots = tuple(
            root.host_path.resolve() for root in roots if root.host_path is not None
        )
        self._native = _REAL_NOTIFICATIONS(roots)

    async def __aenter__(self) -> _ObservedNotifications:
        await self._native.start()
        self._watches.acquired(self._roots)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del exc_type, exc, traceback
        await self._native.aclose()
        self._watches.released(self._roots)

    def watch_directory(self, token: str, relative: str, descriptor: int) -> None:
        self._native.watch_directory(token, relative, descriptor)

    def retain_directories(self, paths: frozenset[tuple[str, str]]) -> None:
        self._native.retain_directories(paths)

    async def receive(self) -> tuple[NativeNotificationHint, ...]:
        return await self._native.receive()


@dataclass(frozen=True)
class _Run:
    client: Client
    host: HostServerState
    context_id: ContextId
    run_id: RunId
    watches: _HeldWatches

    def snapshot(self) -> ContextState:
        return self.host.services.runtime.resident_state(self.context_id)

    def events(self):
        return tuple(
            record
            for record in self.snapshot().events.subscriptions
            if record.subscription.registered_by_run_id == self.run_id
        )

    def agent_events(self):
        return tuple(
            record
            for record in self.events()
            if record.subscription.origin is EventSubscriptionOrigin.AGENT
        )


@dataclass(frozen=True)
class _Session:
    client: Client
    host: HostServerState
    watches: _HeldWatches

    async def start(self, key: str) -> _Run:
        started = await self.client.contexts.create(
            ContextCreateRequest(
                instructions="observe file Events while the Run is active",
                spec=ContextCreateSpec(
                    model_id="fake-model",
                    mcp_servers=(),
                ),
            ),
            idempotency_key=IdempotencyKey(key),
        )
        assert isinstance(started, Success), started
        receipt = started.unwrap()
        snapshot = await wait_for_context_state(
            self.host,
            context_id=receipt.context_id,
            predicate=lambda state: bool(state.runs),
            what="the created Context's first execution",
        )
        return _Run(
            client=self.client,
            host=self.host,
            context_id=ContextId(receipt.context_id),
            run_id=snapshot.runs[0].invocation.run_id,
            watches=self.watches,
        )


@asynccontextmanager
async def _opened(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    programs: Sequence[str],
    no_progress_limit: int | None = None,
) -> AsyncIterator[_Session]:
    watches = _HeldWatches()
    monkeypatch.setattr(
        event_source_binding, "NativeNotifications", watches.notifications
    )
    store_root = tmp_path / "instance"
    if no_progress_limit is not None:
        write_runtime_overlay(
            store_root,
            {"step_execution": {"max_steps_without_progress": no_progress_limit}},
        )
    async with scripted_inference(store_root, monkeypatch, programs):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            host = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                yield _Session(client=client, host=host, watches=watches)


async def _wait_for_phase(run: _Run, phase: RunPhase) -> None:
    await wait_for_run_phase(
        run.host,
        context_id=str(run.context_id),
        run_id=str(run.run_id),
        phase=phase,
    )


async def _assert_context_watcher_is_armed(run: _Run) -> None:
    await run.watches.wait_until(bool, what="an armed Context Event watcher")


async def _assert_no_watcher(watches: _HeldWatches) -> None:
    await watches.wait_until(lambda roots: not roots, what="no held watcher roots")


_SUBSCRIBE_AND_SUSPEND = execute_python_turn(
    "Subscribing to new text files in the Run workspace, then waiting.",
    """await events.subscribe(
    source=events.source.file.watch([\"*.txt\"], changes=[\"created\"]),
)
await suspend()""",
)
_SUBSCRIBE_FOR_EVENT_EXECUTION = execute_python_turn(
    "Keep a Context Event that starts a Run when a file arrives.",
    """await events.subscribe(
    source=events.source.file.watch(["arrivals/*.txt"], changes=["created"]),
)
await suspend()""",
)
_VERIFY_EVENT_RUN_FIRING = execute_python_turn(
    "Verify the file Event that started this Run.",
    """firing = next(item.gist for item in me.mailbox[me.step] if item.meta["name"] == "event.fired")
assert firing["event"]["kind"] == "file"
assert firing["event"]["path"] == "arrivals/hit.txt"
assert firing["event"]["change"] == "created"
return True""",
)
_RETURN = execute_python_turn("Return after the Event is registered.", "return True")
_FAIL = execute_python_turn(
    "Trying the one approach available.",
    'raise RuntimeError("the only approach is unavailable")',
)


@pytest.mark.anyio
async def test_a_failed_run_releases_its_watchers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _opened(
        tmp_path,
        monkeypatch,
        (_FAIL,) * 4,
        no_progress_limit=3,
    ) as session:
        run = await session.start("run:watch-fails")
        await _wait_for_phase(run, RunPhase.FAILED)
        await _assert_no_watcher(session.watches)


@pytest.mark.anyio
async def test_a_runtime_watch_registered_after_its_run_ended_is_not_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host: list[HostServerState] = []
    submit = ContextHostRuntime.submit

    async def register_after_run_ended(runtime, context_id, command, **arguments):
        data = command.data
        if (
            isinstance(data, RegisterEventSubscription)
            and data.subscription.origin is EventSubscriptionOrigin.RUNTIME
        ):
            await wait_for_run_phase(
                host[0],
                context_id=str(context_id),
                run_id=str(data.subscription.registered_by_run_id),
                phase=RunPhase.SUCCEEDED,
            )
        return await submit(runtime, context_id, command, **arguments)

    monkeypatch.setattr(ContextHostRuntime, "submit", register_after_run_ended)
    async with _opened(tmp_path, monkeypatch, (_RETURN,)) as session:
        host.append(session.host)
        run = await session.start("run:watch-late")
        await _wait_for_phase(run, RunPhase.SUCCEEDED)
        await wait_for_context_state(
            session.host,
            context_id=str(run.context_id),
            predicate=lambda state: any(
                record.subscription.origin is EventSubscriptionOrigin.RUNTIME
                and record.subscription.registered_by_run_id == run.run_id
                for record in state.events.subscriptions
            ),
            what="the late Runtime Event registration",
            run_id=run.run_id,
        )
        await _assert_no_watcher(session.watches)


@pytest.mark.anyio
async def test_separate_external_runs_keep_their_context_watchers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _opened(
        tmp_path,
        monkeypatch,
        (_SUBSCRIBE_FOR_EVENT_EXECUTION, _SUBSCRIBE_FOR_EVENT_EXECUTION),
    ) as session:
        first = await session.start("run:watch-first")
        await _wait_for_phase(first, RunPhase.WAITING)
        await _assert_context_watcher_is_armed(first)
        [first_event] = first.agent_events()
        assert first_event.status is EventSubscriptionStatus.ACTIVE

        cancelled_first = await first.client.contexts.cancel(
            SDKContextId(str(first.context_id)),
            PublicContextControlRequest(
                expected_revision=(
                    await first.client.contexts.state(
                        SDKContextId(str(first.context_id))
                    )
                )
                .unwrap()
                .control_revision
            ),
            idempotency_key=IdempotencyKey("run:watch-first-cancel"),
        )
        assert isinstance(cancelled_first, Success), cancelled_first
        await _wait_for_phase(first, RunPhase.WAITING)
        [first_event] = first.agent_events()
        assert first_event.status is EventSubscriptionStatus.ACTIVE

        current = await session.start("run:watch-next")
        assert current.context_id != first.context_id
        assert current.run_id != first.run_id
        await _wait_for_phase(current, RunPhase.WAITING)
        await current.watches.wait_until(
            lambda roots: len(roots) >= 2,
            what="Context watchers for both external Runs",
        )
        [current_event] = current.agent_events()
        assert current_event.status is EventSubscriptionStatus.ACTIVE

        cancelled = await current.client.contexts.cancel(
            SDKContextId(str(current.context_id)),
            PublicContextControlRequest(
                expected_revision=(
                    await current.client.contexts.state(
                        SDKContextId(str(current.context_id))
                    )
                )
                .unwrap()
                .control_revision
            ),
            idempotency_key=IdempotencyKey("run:watch-next-cancel"),
        )
        assert isinstance(cancelled, Success), cancelled
        await _wait_for_phase(current, RunPhase.WAITING)
        [current_event] = current.agent_events()
        assert current_event.status is EventSubscriptionStatus.ACTIVE
        await current.watches.wait_until(
            lambda roots: len(roots) >= 2,
            what="both Context watchers after Run settlement",
        )

    await _assert_no_watcher(session.watches)


@pytest.mark.anyio
async def test_closing_a_context_releases_its_native_watch_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _opened(
        tmp_path, monkeypatch, (_SUBSCRIBE_FOR_EVENT_EXECUTION,)
    ) as session:
        run = await session.start("run:watch-context-close")
        await _wait_for_phase(run, RunPhase.WAITING)
        await _assert_context_watcher_is_armed(run)
        [event] = run.agent_events()
        assert event.status is EventSubscriptionStatus.ACTIVE

        closed = await session.client.workspaces.archive(
            SDKContextId(str(run.context_id)),
            PublicWorkspaceArchiveRequest(
                expected_revision=run.snapshot().record.revision
            ),
            wait_for_archived=True,
            idempotency_key=IdempotencyKey("workspace:watch-context-close"),
        )
        assert isinstance(closed, Success), closed
        assert run.snapshot().record.lifecycle is ContextLifecycle.CLOSED
        await _assert_no_watcher(session.watches)


@pytest.mark.anyio
async def test_a_context_event_starts_a_run_after_its_registering_run_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _opened(
        tmp_path,
        monkeypatch,
        (_SUBSCRIBE_FOR_EVENT_EXECUTION, _VERIFY_EVENT_RUN_FIRING),
    ) as session:
        registering_run = await session.start("run:watch-event-run")
        await _wait_for_phase(registering_run, RunPhase.WAITING)
        assert run_outcome(registering_run.snapshot()).status is (
            RunOutcomeStatus.PENDING
        )

        [event] = registering_run.agent_events()
        assert event.status is EventSubscriptionStatus.ACTIVE
        await _assert_context_watcher_is_armed(registering_run)

        workspace = context_workspace_root(
            tmp_path / "instance", registering_run.context_id
        )
        arrival = workspace / "arrivals" / "hit.txt"
        arrival.parent.mkdir(parents=True, exist_ok=True)
        arrival.write_text("one matching arrival\n", encoding="utf-8")

        fired_state = await wait_for_context_state(
            session.host,
            context_id=str(registering_run.context_id),
            predicate=lambda state: state.events.require(
                event.subscription.subscription_id
            ).last_fired_message_id
            is not None
            and any(
                run.invocation.wake_message_id
                == state.events.require(
                    event.subscription.subscription_id
                ).last_fired_message_id
                for run in state.runs
            ),
            what="a same-Context execution admitted by the persistent event input",
        )
        fire_id = fired_state.events.require(
            event.subscription.subscription_id
        ).last_fired_message_id
        [event_run] = [
            run for run in fired_state.runs if run.invocation.wake_message_id == fire_id
        ]
        assert event_run.invocation.context_id == registering_run.context_id
        assert event_run.invocation.run_id != registering_run.run_id
        await wait_for_run_phase(
            session.host,
            context_id=str(registering_run.context_id),
            run_id=str(event_run.invocation.run_id),
            phase=RunPhase.SUCCEEDED,
        )
        assert run_outcome(registering_run.snapshot()).output is True

        [event] = registering_run.agent_events()
        assert event.status is EventSubscriptionStatus.ACTIVE
        await session.watches.wait_until(
            lambda roots: workspace.resolve() in roots,
            what="the persistent Context Event watcher on the registering workspace",
        )

    await _assert_no_watcher(session.watches)


pytestmark = [
    pytest.mark.contract_family("runtime.handles"),
    pytest.mark.no_dashboard_release_input,
]


@pytest.mark.anyio
async def test_archiving_a_native_workspace_releases_its_file_watcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    subscribe = execute_python_turn(
        "Watch for arrivals.",
        'await events.subscribe(source=events.source.file.watch(["arrivals/*.txt"], changes=["created"]))',
    )
    async with _opened(tmp_path, monkeypatch, (subscribe, "Watching.")) as session:
        run = await session.start("native:watch-context-close")
        await wait_for_context_state(
            session.host,
            context_id=str(run.context_id),
            predicate=lambda current: bool(current.runs)
            and current.runs[-1].settled_at is not None
            and any(
                record.subscription.origin is EventSubscriptionOrigin.AGENT
                and record.status is EventSubscriptionStatus.ACTIVE
                for record in current.events.subscriptions
            ),
            what="the native workspace to settle with its watch active",
        )
        await _assert_context_watcher_is_armed(run)
        revision = run.snapshot().record.revision
        closed = await session.client.workspaces.archive(
            SDKContextId(str(run.context_id)),
            PublicWorkspaceArchiveRequest(expected_revision=revision),
            wait_for_archived=True,
            idempotency_key=IdempotencyKey("native:watch-context-close"),
        )
        assert isinstance(closed, Success), closed
        await _assert_no_watcher(session.watches)
