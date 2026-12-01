"""Context stop joins real owned notification resources before returning."""

from pathlib import Path

import anyio
import pytest
from helpers.file_watch_authority import (
    file_watch_authority,
    prepared_host_watch_source,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.data_plane_binding import OwnedDataPlaneSurfaceBinding
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    EventSubscription,
    EventSubscriptionOrigin,
    FileEventSource,
    MsgActionSpec,
    SubscriptionId,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.runtime.event_source_binding import EventSourceBindingRuntime
from perdura.infra.runtime.native_notification import NativeNotifications
from perdura.kernel.context.events.models import EventState
from perdura.kernel.context.filesystem import ContextFilesystemRoots
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.instance.webhooks import InstanceWebhookState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import MessageLogPage
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)

_CONTEXT = ContextId("context-watch-lifecycle")


class _Runtime:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        record = ContextRecord(
            context_id=_CONTEXT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Watch lifecycle",
            goal="Release native resources",
        )
        run_id = RunId("watch-lifecycle-run")
        run = RunRecord(
            invocation=RunInvocation(
                context_id=_CONTEXT,
                run_id=run_id,
                operation_id=OperationId("watch-lifecycle-operation"),
            ),
            permission_goal_epoch=record.permission_goal_epoch,
            responsible_endpoint_id=context_endpoint_id(_CONTEXT),
            driver=LlmDriverSpec(model_id=None, description="Observe actual source"),
            configuration=resolve_context(
                ContextLineage(nodes=(record,)),
                defaults=ExecutionSettings(sandbox=SandboxMode.WORKSPACE_WRITE),
            ),
            phase=RunPhase.RUNNING,
            attempt=AttemptOrdinal(1),
            admitted_message_id=MessageId("watch-admitted"),
            admitted_at=OccurredAt(1),
            transition_message_id=MessageId("watch-started"),
            transitioned_at=OccurredAt(2),
            started_at=OccurredAt(2),
            system_recovery_ceiling=3,
        )
        subscription = EventSubscription(
            subscription_id=SubscriptionId("watch-lifecycle"),
            owner_context_id=_CONTEXT,
            registered_by_run_id=run_id,
            origin=EventSubscriptionOrigin.AGENT,
            source=FileEventSource(paths=("*.txt",)),
            filesystem_source=prepared_host_watch_source(root),
            action=MsgActionSpec(text="Changed"),
        )
        self.state = ContextState(
            record=record,
            runs=(run,),
            events=EventState().register(subscription, MessageId("watch-registered")),
        )

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        assert context_id == _CONTEXT
        return self.state

    def filesystem_roots(
        self, context_id: ContextId, run_id: RunId | None
    ) -> ContextFilesystemRoots:
        assert context_id == _CONTEXT
        return ContextFilesystemRoots(
            workspace_namespace=FilesystemNamespace.HOST,
            workspace=self.root,
            shared=self.root / "shared",
        )

    def command_time(self) -> OccurredAt:
        return OccurredAt(1)

    def new_deadline(self) -> LocalDeadline:
        return create_local_deadline(10)

    async def read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage:
        return ()

    @property
    def webhook_state(self) -> InstanceWebhookState:
        return InstanceWebhookState()

    async def submit_instance(self, command: Command) -> object:
        raise AssertionError("Lifecycle-only source must not submit instance commands")

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> object:
        raise AssertionError("Lifecycle-only source must not submit Context commands")


async def _no_declarations(run: RunRecord) -> tuple[OwnedDataPlaneSurfaceBinding, ...]:
    return ()


def _bindings(root: Path) -> EventSourceBindingRuntime:
    runtime = _Runtime(root / "watched")
    return EventSourceBindingRuntime(
        runtime=runtime,
        declarations=_no_declarations,
        file_sources=file_watch_authority(runtime, root),
    )


@pytest.mark.anyio
async def test_stop_immediately_after_start_joins_the_binding_task(
    tmp_path: Path,
) -> None:
    runtime = _bindings(tmp_path)
    async with anyio.create_task_group() as task_group:
        await runtime.start(_CONTEXT, task_group)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await runtime.stop(_CONTEXT)
    await runtime.stop(_CONTEXT)


@pytest.mark.anyio
async def test_context_stop_waits_until_native_resources_have_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    armed, closing, release, closed = (anyio.Event() for _ in range(4))

    class HeldNotifications(NativeNotifications):
        async def start(self) -> None:
            await super().start()
            armed.set()

        async def aclose(self) -> None:
            with anyio.CancelScope(shield=True):
                closing.set()
                await release.wait()
                await super().aclose()
                closed.set()

    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications",
        HeldNotifications,
    )
    runtime = _bindings(tmp_path)
    async with anyio.create_task_group() as task_group:
        await runtime.start(_CONTEXT, task_group)
        await runtime.reconcile(_CONTEXT)
        await armed.wait()
        finished = anyio.Event()

        async def stop() -> None:
            await runtime.stop(_CONTEXT)
            finished.set()

        task_group.start_soon(stop)
        await closing.wait()
        assert not finished.is_set()
        assert not closed.is_set()
        release.set()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await finished.wait()
        assert closed.is_set()
        await runtime.stop(_CONTEXT)


@pytest.mark.anyio
async def test_cancelling_an_armed_watcher_joins_without_a_notify_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    armed, closed = anyio.Event(), anyio.Event()

    class ObservedNotifications(NativeNotifications):
        async def start(self) -> None:
            await super().start()
            armed.set()

        async def aclose(self) -> None:
            await super().aclose()
            closed.set()

    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications",
        ObservedNotifications,
    )
    runtime = _bindings(tmp_path)
    async with anyio.create_task_group() as task_group:
        await runtime.start(_CONTEXT, task_group)
        await runtime.reconcile(_CONTEXT)
        await armed.wait()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await runtime.stop(_CONTEXT)
        assert closed.is_set()
    await runtime.stop(_CONTEXT)
